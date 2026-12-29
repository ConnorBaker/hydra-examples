# Exercise the real installation helpers with a fake API. Run each invocation
# under errexit like the packaged operator, including deliberate failures.
set -euo pipefail
umask 077
if [[ $# == 2 ]]; then
  d=$(mktemp -d)
  trap 'rm -rf "$d"' EXIT
  export HELPER_SCRIPT=$2
  run() { bash "$0" "$1" "$d" "$2"; }
  for scenario in ready-uid ready-image; do
    mkdir "$d/$scenario"
    if bash "$0" "$1" "$d/$scenario" "$scenario" >"$d/log" 2>&1 ||
      [[ ! -s $d/$scenario/fleet-roster.uid || -e $d/$scenario/writers ]]; then cat "$d/log"; exit 1; fi
  done
  for scenario in lost missing changed-uid missing-uid failed override receipt repeated image changed error mixed partial absent existing race; do
    rc=0
    run "$1" "$scenario" >"$d/log" 2>&1 || rc=$?
    case $scenario in
      lost) [[ $rc == 68 ]] ;;
      missing-uid) grep -q 'Missing original roster Pod UID' "$d/log" ;;
      existing) grep -q 'Outstanding roster helper' "$d/log" ;;
      race) grep -q 'AlreadyExists' "$d/log" ;;
      error) grep -q 'Could not observe' "$d/log" ;;
      mixed|image) grep -q 'Different pending roster' "$d/log" ;;
      partial|absent) grep -q 'check partial roster' "$d/log" ;;
      *) grep -q 'Missing or conflicting helper receipt' "$d/log" ;;
    esac || { cat "$d/log"; echo "Unexpected result: $scenario $rc" >&2; exit 1; }
    [[ $rc != 0 ]]
    [[ $(wc -l < "$d/writers") == 1 && ! -e $d/fleet-receipts.json && ! -e $d/fleet-roster.complete ]]
  done
  run "$1" recover
  [[ -s $d/fleet-roster.complete && ! -e $d/fleet-receipts.pending.json ]]
  run "$1" reinstall
  cp "$d/fleet-receipts.json" "$d/saved"
  for scenario in upgrade diverged bad-record; do
    if run "$1" "$scenario" >"$d/log" 2>&1; then
      echo "Changed roster or installation accepted: $scenario" >&2; exit 1
    fi
    grep -q 'Roster checkpoint or live binding mismatch' "$d/log" || { cat "$d/log"; exit 1; }
  done
  mv "$d/saved" "$d/fleet-receipts.json"
  mv "$d/fleet-roster.started" "$d/start"
  mv "$d/fleet-roster.complete" "$d/done"
  mv "$d/fleet-roster.uid" "$d/uid"
  if run "$1" missing-files >"$d/log" 2>&1; then exit 1; fi
  grep -q 'Missing required roster witnesses' "$d/log"
  echo '{"version":1}' >"$d/fleet-receipts.json"
  if run "$1" old-install >"$d/log" 2>&1; then exit 1; fi
  grep -q 'Expected the original version 2 fleet record' "$d/log"
  [[ $(wc -l < "$d/writers") == 1 ]]
  # Command substitution disables implicit errexit: check exit, not just
  # the JSON prefix, with the packaged helper itself.
  # shellcheck disable=SC1090
  source "$2"
  # KCTL is invoked indirectly by the dynamically loaded run_helper.
  # shellcheck disable=SC2329
  transport() {
    case $1 in
      run)
        # A failed helper substitution must not silently pass an empty
        # override to the mock transport with errexit disabled.
        jq -e '.spec.initContainers[0].name == "prepare-postgres" and
          .spec.containers[0].volumeMounts[1].name == "pg-private"' <<< "${5#--overrides=}" >/dev/null || return 1
        [[ ${6-} == --attach && $failure != create ]] || return 1
        # The attach stream may contain plausible but incomplete output.
        echo '{"scope":"other"}'
        [[ $failure != failed ]] ;;
      logs) echo '{"scope":"aa"}'; [[ $failure != logs ]] ;;
      delete) : ;;
      *) return 1 ;;
    esac
  }
  KCTL=(transport)
  for failure in logs create failed none; do
    rc=0
    out=$(run_helper probe image '' nonroot nostdin pg observe-fleet roster) || rc=$?
    if [[ $failure == none ]]; then [[ $rc == 0 && $out == '{"scope":"aa"}' ]]; else [[ $rc != 0 ]]; fi
  done
  echo 'Roster: 1 uncertain write, 17 refusals, recovery, compatible reinstall, 4 restore refusals, legacy refusal and transport controls'
  exit 0
fi

# shellcheck disable=SC1090
source "$1"
# shellcheck disable=SC1090
source "$HELPER_SCRIPT"
STATE_DIR=$2 scenario=$3
cd "$STATE_DIR"
export IMAGE=pinned tmp=$PWD SOURCES='{}' BINDINGS='{}'
# shellcheck disable=SC2034  # consumed by the sourced installer
KCTL=(api)
case $scenario in
  missing-uid) mv fleet-roster.uid withheld ;;
  failed) mv withheld fleet-roster.uid ;;
  ready-*|lost) echo '{"record":1,"version":2}' > fleet-receipts.pending.json ;;
  image|upgrade|existing|race) IMAGE=different ;;
  partial) mv fleet-roster.started old-intent; mv fleet-roster.uid old-uid ;;
  recover) mv old-intent fleet-roster.started; mv old-uid fleet-roster.uid ;;
  mixed) cp fleet-roster.started fleet-roster.saved; echo false >fleet-roster.started ;;
esac
if [[ $scenario == partial ]]; then mv -T fleet-roster.saved old-intent; fi
if [[ $scenario == bad-record ]]; then echo '{"record":2,"version":2}' >fleet-receipts.json; fi
check_worker_set() { :; }
nix_eval() { echo '{"a":{},"b":{}}'; }
observed_scopes='[{"lane":"a","scope":"1234"},{"lane":"b","scope":"5678"}]'
run_helper() {
  case $7 in
    observe-fleet)
      case ${8:-} in
        setup-b)
          [[ $scenario == ready-* || $scenario == lost || $scenario == existing || $scenario == race ]] || { echo 'check partial roster' >&2; exit 1; }
          echo '{}' ;;
        roster)
          case $scenario in
            error) echo "$observed_scopes"; return 19 ;;
            changed|diverged|missing-files) echo "${observed_scopes/1234/1235}" ;;
            *) echo "$observed_scopes" ;;
          esac ;;
        *) echo '{}' ;;
      esac ;;
    *) exit 1 ;;
  esac
}
delete_owned() { [[ $* == 'pods hydra-fleet-roster original' && $scenario == recover ]]; }
api() {
  case $1 in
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
