# Exercise the real installation helpers with a fake API. Run each invocation
# under errexit like the packaged operator, including deliberate failures.
set -euo pipefail
umask 077
if [[ $# == 2 ]]; then
  d=$(mktemp -d)
  trap 'rm -rf "$d"' EXIT
  run=(bash "$(realpath "$0")" "$(realpath "$1")" "$(realpath "$2")")
  cd "$d"
  for scenario in ready-uid ready-image; do
    mkdir "$scenario"
    if "${run[@]}" "$scenario" "$scenario" >log 2>&1 ||
      [[ -e $scenario/unexpected || ! -s $scenario/fleet-roster.uid || -e $scenario/writers ]]; then cat log; exit 1; fi
  done
  for scenario in lost missing changed-uid missing-uid failed override receipt repeated image changed error create attach \
                  mixed partial absent existing race recover reinstall upgrade diverged bad-record missing-files old-install; do
    rc=0
    "${run[@]}" . "$scenario" >log 2>&1 || rc=$?
    [[ ! -e unexpected && $(wc -l < writers) == 1 ]]
    case $scenario in
      recover|reinstall)
        [[ $rc == 0 && -s fleet-roster.complete && ! -e fleet-receipts.pending.json && -e deleted ]] || { cat log; exit 1; }
        continue ;;
      upgrade|diverged|bad-record) reason='Roster checkpoint or live binding mismatch' ;;
      missing-files) reason='Missing required roster witnesses' ;;
      old-install) reason='Expected the original version 2 fleet record' ;;
      *)
        [[ ! -e fleet-receipts.json && ! -e fleet-roster.complete && ! -e deleted ]]
        case $scenario in
          lost) [[ $rc == 68 ]]; continue ;;
          missing-uid) reason='Missing original roster Pod UID' ;;
          existing) reason='Outstanding roster helper' ;;
          race) reason=AlreadyExists ;;
          error|create|attach) reason='Could not observe' ;;
          mixed|image) reason='Different pending roster' ;;
          partial|absent) reason='check partial roster' ;;
          *) reason='Missing or conflicting helper receipt' ;;
        esac ;;
    esac
    if [[ $rc == 0 ]] || ! grep -Fq "$reason" log; then
      cat log; echo "Unexpected result: $scenario $rc, expected $reason" >&2; exit 1
    fi
  done
  echo 'Roster: 1 uncertain write, 19 refusals including transport, recovery, compatible reinstall, 4 restore refusals and legacy refusal'
  exit 0
fi

# shellcheck disable=SC1090
source "$1"
# shellcheck disable=SC1090
source "$2"
cd "$3"
STATE_DIR=$PWD scenario=$4
export IMAGE=pinned tmp=$PWD SOURCES='{}' BINDINGS='{}'
# shellcheck disable=SC2034  # consumed by the sourced installer
KCTL=(api)
case $scenario in
  missing-uid) mv fleet-roster.uid withheld ;;
  failed) mv withheld fleet-roster.uid ;;
  ready-*|lost) echo '{"record":1,"version":2}' > fleet-receipts.pending.json ;;
  image|upgrade|existing|race) IMAGE=different ;;
  mixed) mv fleet-roster.started old-intent; echo false >fleet-roster.started ;;
  partial) rm fleet-roster.started; mv fleet-roster.uid old-uid ;;
  recover) mv old-intent fleet-roster.started; mv old-uid fleet-roster.uid ;;
  bad-record) mv fleet-receipts.json saved; echo '{"record":2,"version":2}' >fleet-receipts.json ;;
  missing-files) mv saved fleet-receipts.json; rm fleet-roster.{started,complete,uid} ;;
  old-install) echo '{"version":1}' >fleet-receipts.json ;;
esac
check_worker_set() { :; }
nix_eval() { echo '{"a":{},"b":{}}'; }
observed_scopes='[{"lane":"a","scope":"1234"},{"lane":"b","scope":"5678"}]'
delete_owned() { [[ $* == 'pods hydra-fleet-roster original' && $scenario == recover ]] && touch deleted; }
api() {
  case $1 in
    # Use the packaged run_helper for every read. A successful attach may
    # miss output, and neither a failed attach nor a failed log is evidence.
    delete)
      if [[ $2 == pod && $3 == hydra-fleet-scopes && $scenario =~ ^(create|attach|error)$ ]]; then
        touch unexpected; return 1
      fi
      [[ $* == 'delete pod hydra-fleet-observe --ignore-not-found' ||
         $* == 'delete pod hydra-fleet-scopes --ignore-not-found' ]] || { touch unexpected; return 1; }
      return 0 ;;
    run)
      [[ ${6-} == --attach ]] || return 1
      observation=$(jq -er 'select(.spec.initContainers[0].name == "prepare-postgres" and
        .spec.containers[0].volumeMounts[1].name == "pg-private") |
        .spec.containers[0].args | select(.[0] == "observe-fleet") | .[1]' <<< "${5#--overrides=}") || return 1
      reader=hydra-fleet-observe
      if [[ $observation == roster ]]; then reader=hydra-fleet-scopes; fi
      [[ $2 == "$reader" ]] || { touch unexpected; return 1; }
      [[ $observation != roster || $scenario != create ]] || return 1
      echo '{"scope":"other"}'
      [[ $observation != roster || $scenario != attach ]] || return 1
      return 0 ;;
    logs)
      [[ $* == "logs $reader" ]] || { touch unexpected; return 1; }
      case $observation:$scenario in
        live:*|setup-b:ready-*|setup-b:lost|setup-b:existing|setup-b:race) echo '{}' ;;
        setup-b:*) echo 'check partial roster' >&2; return 1 ;;
        roster:error) echo "$observed_scopes"; return 19 ;;
        roster:changed|roster:diverged|roster:missing-files) echo "${observed_scopes/1234/1235}" ;;
        roster:*) echo "$observed_scopes" ;;
        *) return 1 ;;
      esac
      return ;;
    create)
      if [[ -e writers ]]; then echo AlreadyExists >&2; return 73; fi
      [[ -s fleet-roster.started && ! -e fleet-roster.uid ]]
      jq -ce '.metadata.uid="original"' > writer-pod
      cat writer-pod; return ;;
    wait)
      jq --arg mode "$scenario" '
        if $mode=="ready-uid" then .metadata.uid="replacement"
        elif $mode=="ready-image" then .spec.containers[0].image="different" else . end' writer-pod
      return ;;
    attach)
      read -r id
      [[ $id == original && $(<fleet-roster.uid) == original ]]
      input=$(roster_sha); [[ $input == "$(jq -r '.spec.containers[0].args[1]' writer-pod)" ]]
      printf '%s %s\n' "$ROSTER_POD" "$input" >> writers
      exit 68 ;;
  esac
  [[ $1 == get && $scenario != missing ]] || return 1
  if [[ $2 == pod && $4 == --ignore-not-found ]]; then
    if [[ $scenario == existing && $3 == hydra-fleet-roster ]]; then echo "pod/$3"; fi
    return
  fi
  local name input message phase=Succeeded
  read -r name input <writers
  [[ $* == "get pods -o json" ]] || return 1
  message="$input:$(roster_sha <<< "$observed_scopes")"
  if [[ $scenario == failed ]]; then phase=Failed; fi
  if [[ $scenario == receipt ]]; then message="${message}0"; fi
  if [[ $scenario == repeated ]]; then echo '{}'; fi
  jq --arg scenario "$scenario" --arg phase "$phase" --arg receipt "$message" --arg name "$name" '
    .status={phase:$phase,containerStatuses:[{name:$name,restartCount:0,state:{terminated:{exitCode:0,message:$receipt}}}]} |
    if $scenario=="changed-uid" then .metadata.uid="replacement"
    elif $scenario=="override" then .spec.containers[0].command=["/bin/true"] else . end | {items:[.]}' writer-pod
}
prepare_fleet
complete_fleet
