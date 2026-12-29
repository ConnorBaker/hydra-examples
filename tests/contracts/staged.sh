# shellcheck shell=bash
# Exercise the real installation shell, filtered Nix renderer and image commands.
# Replace Pod transport, read-only observations and initializer children, not
# the preparation decision or request generation. Each attempt has its own shell.
set -euo pipefail
umask 077
if [[ $# == 5 ]]; then
  export FIXTURE=$1 INSTALLER=$2 RENDERER=$3 LIB=$4 ENTRY=$5
  COMMANDS=$(realpath "${0%/*}/commands.sh")
  export COMMANDS
  for shared in false true; do
    export shared
    for scenario in good conflict wrong-host mixed-authority duplicate repeated-field repeated-receipt transport lost-a lost-b bad-b unexpected-work false-result; do
      dir=$(mktemp -d)
      bash "$COMMANDS" --prepare "$dir"
      run() { bash "$0" "$dir" "$1" >"$dir/log" 2>&1; }
      if [[ $scenario == good ]]; then
        reject() {
          if run "$1"; then echo "Accepted $1" >&2; exit 1; fi
          [[ ! -e $dir/unexpected-handoff ]] || { echo "Reached roster: $1" >&2; exit 1; }
          grep -q "$2" "$dir/log" || { cat "$dir/log" >&2; exit 1; }
        }
        printf '{"version":1,"version":2}' >"$dir/fleet-receipts.json"
        reject duplicate-record 'Repeated fleet field'
        mv "$dir/fleet-receipts.json" "$dir/fleet-receipts.legacy.json"
        reject orphan 'Operator state exists without an installation record'
        rm "$dir/fleet-receipts.legacy.json"
        run good || { cat "$dir/log" >&2; exit 1; }
        reject pending-image 'original bootstrap image'
        reject pending-work 'Work appeared before roster'
        run pending || { cat "$dir/log" >&2; exit 1; }
        # A successful original roster command may remain after a lost
        # response. Bind it to the exact pending record, input and image.
        run retained || { cat "$dir/log" >&2; exit 1; }
        reject retained-other-uid 'Outstanding roster helper'
        rm "$dir/fleet-roster.started" "$dir/fleet-roster.uid"
        cp "$dir/fleet-receipts.pending.json" "$dir/fleet-receipts.json"
        reject conflicting 'Missing or conflicting installation records'
        rm "$dir/fleet-receipts.pending.json"
        run saved || { cat "$dir/log" >&2; exit 1; }
        reject other-uid 'Conflicting bootstrap Pods'
        reject restarted 'Unconfirmed bootstrap writer'
        reject override 'Unconfirmed bootstrap writer'
        reject running-roster 'Unconfirmed bootstrap writer'
        reject foreign-roster 'Outstanding roster helper'
        reject listing-failed 'Failed deployment read'
        reject paged 'Incomplete deployment listing'
        # A stale backup cannot erase the v2 witness requirement.
        cp "$dir/fleet-receipts.json" "$dir/current"
        jq '.version=1' "$dir/current" > "$dir/fleet-receipts.json"
        reject downgrade 'Unconfirmed bootstrap'
        mv "$dir/current" "$dir/fleet-receipts.json"
        # After successful publication Kubernetes may collect both Pods.
        # The original evidence must still match.
        : >"$dir/writers"
        run saved || { cat "$dir/log" >&2; exit 1; }
        mv "$dir/fleet-bootstrap.complete" "$dir/withheld"
        reject missing-proof 'Unconfirmed bootstrap'
        [[ $(wc -l <"$dir/trace") == 4 && $(wc -l <"$dir/accepted") == 5 ]]
        # Removing all the evidence must not bypass the check, for either
        # filename or format. No writer may be invoked to replace it.
        rm "$dir"/fleet-bootstrap-{a,b}.started "$dir/fleet-receipts.json"
        for file in fleet-receipts.json fleet-receipts.pending.json; do
          for v in 1 2; do
            jq --argjson v "$v" '.version=$v' "$dir/saved" >"$dir/$file"
            reject no-proof 'Unconfirmed bootstrap'
          done
          rm "$dir/$file"
        done
        [[ $(wc -l <"$dir/trace") == 4 && ! -e $dir/fleet-roster.started ]]
      else
        if run "$scenario"; then echo "Accepted $scenario" >&2; exit 1; fi
        if [[ $scenario == repeated-* ]]; then grep -q 'Repeated fleet field' "$dir/log"; fi
        n=3
        if [[ $scenario == lost-b || $scenario == bad-b || $scenario == unexpected-work ]]; then n=4; fi
        [[ $(wc -l <"$dir/trace") == "$n" && -s $dir/fleet-bootstrap-a.started ]]
        if [[ $n == 3 ]]; then [[ ! -e $dir/fleet-bootstrap-b.started ]]; else [[ -s $dir/fleet-bootstrap-b.started ]]; fi
        # Fresh writer Pod may have vanished. A surviving intent alone must
        # preclude replay, even on a second invocation with healthy responses.
        if run retry; then echo "Replayed $scenario" >&2; exit 1; fi
        [[ $(wc -l <"$dir/trace") == "$n" && ! -e $dir/accepted ]]
        [[ ! -e $dir/fleet-receipts.pending.json && ! -e $dir/fleet-receipts.json ]]
      fi
      rm -r "$dir"
    done
  done
  echo 'Staged EKS: both routes, fresh + pending + saved, twelve interrupted or rejected setups each, no repeated writer'
  exit 0
fi

cd "$1"
scenario=$2
# shellcheck disable=SC1090
source "$INSTALLER"
# Only the namespace lacks releases. Control installation has its own API tests.
control_install() { [[ $1 == unstarted ]]; }
# shellcheck disable=SC2034  # Variables referenced by the sourced installer.
{
  STATE_DIR=$PWD tmp=$PWD IMAGE=pinned
  if [[ $scenario == pending-image ]]; then IMAGE=other; fi
  KCTL=(api)
  jq -c --argjson shared "$shared" 'if $shared then .shared.eks else .paired.eks end' "$FIXTURE" >case.json
  jq -c .saved case.json >saved
  SOURCES=$(jq -c .sources saved)
  BINDINGS=$(jq -c .bindings saved)
}
touch writers
if [[ $scenario == retained* ]]; then
  echo original-roster >fleet-roster.uid
  digest=$(roster_sha <<< fixture)
  printf '%s\n' "$(roster_sha < fleet-receipts.pending.json)" "$digest" "$IMAGE" | roster_sha >fleet-roster.started
fi
if [[ $scenario == repeated-receipt ]]; then touch duplicate-receipt; fi
api() {
  case "$*" in
    'get configmaps -o json'|'get replicasets,pods -l hydra.io/autoscale=true -o json') echo '{"items":[]}' ;;
    'get deployments -o json')
      if [[ $scenario == paged ]]; then echo '{"metadata":{"continue":"more"},"items":[]}'; return; fi
      echo '{"items":[]}'
      if [[ $scenario == listing-failed ]]; then echo 'Failed deployment read' >&2; return 71; fi ;;
    'get pods -o json')
      if [[ $scenario == retry ]]; then echo '{"items":[]}'; return; fi
      jq -cs --argjson guard "$(roster_guard)" --arg input "${digest:-}" --arg mode "$scenario" '
        if $mode == "other-uid" then .[0].metadata.uid = "other"
        elif $mode == "override" then .[1].spec.containers[0].command = ["/bin/true"]
        elif $mode == "restarted" then .[1].status.containerStatuses[0].restartCount = 1
        elif ($mode | startswith("retained")) then
          . + [ (.[0] | .metadata.name = "hydra-fleet-roster" | .spec.containers[0].name = .metadata.name |
            .metadata.uid=(if $mode=="retained-other-uid" then "changed" else "original-roster" end) |
            .spec.containers[0] += $guard |
            .status.containerStatuses[0].name = .metadata.name | .spec.containers[0].args = ["install-rosters",$input] |
            .status.containerStatuses[0].state.terminated.message = ($input + ":" + $input)) ]
        elif $mode == "running-roster" or $mode == "foreign-roster" then
          . + [ (.[0] | .metadata.name = "hydra-fleet-roster" | .spec.containers[0].name = .metadata.name |
            .metadata.uid=(if $mode=="retained-other-uid" then "changed" else "original-roster" end) |
            .spec.containers[0] += $guard |
            .status.containerStatuses[0].name = .metadata.name |
            .status.phase = (if $mode == "running-roster" then "Running" else "Succeeded" end)) ]
        else . end | {items:.}' writers ;;
    *) echo "Unexpected API call $*" >&2; return 1 ;;
  esac
}
nix_eval() {
  if [[ $scenario == false-result && $1 == *f.preparing* ]]; then echo false; return; fi
  nix --extra-experimental-features nix-command eval --store dummy:// --impure --json \
    --expr "let f = import $RENDERER { lib = import $LIB; installer = true; sharedEvaluation = $shared; }; in $1"
}
run_helper() {
  local result
  case $7 in
    sources-v2)
      [[ $scenario != saved && $scenario != pending && $scenario != retained ]] || return 1
      [[ $5 == nostdin && -z $6 && $8 == bootstrap-staged-v1 ]] || return 1
      bash "$COMMANDS" "$ENTRY" "$7" "$8" ;;
    observe-fleet)
      case ${8:-live} in
        fresh) : ;;
        setup-a)
          jq -c '.live | del(.lanes.b.source, .lanes.b.ledger)' case.json
          case $scenario in duplicate) echo '{}' ;; transport) return 71 ;; esac ;;
        setup-b)
          if [[ $scenario == pending-work ]]; then echo 'Work appeared before roster' >&2; return 1; fi
          [[ $scenario != unexpected-work ]] || return 1
          jq -c .live case.json ;;
        live) jq -c .live case.json ;;
        *) return 1 ;;
      esac ;;
    bootstrap-fleet-?-v1)
      [[ $5 == once && $6 == hydra-postgres-bootstrap ]] || return 1
      [[ -s $STATE_DIR/fleet-bootstrap-${1##*-}.started ]] || return 1
      jq -nc --arg name "$1" --arg image "$2" --arg cmd "$7" --arg digest "$8" '
        {metadata:{name:$name,uid:("uid-"+$name)},spec:{restartPolicy:"Never",
          containers:[{name:$name,image:$image,args:[$cmd,$digest]}]},
          status:{phase:"Succeeded",containerStatuses:[{name:$name,restartCount:0,
            state:{terminated:{exitCode:0}}}]}}' >>writers || return 1
      result=$(bash "$COMMANDS" "$ENTRY" "$7" "$8") || return 1
      case "$scenario:$7" in
        repeated-field:*a-v1) printf '{"receipt_a":false,%s\n' "${result#\{}" ;;
        conflict:*a-v1) jq '.receipt_a.managedWarmQueue.scope="foreign"' <<<"$result" ;;
        wrong-host:*a-v1) jq '.receipt_a.host="foreign"' <<<"$result" ;;
        mixed-authority:*a-v1) jq '.authorities |= reverse' <<<"$result" ;;
        lost-a:*a-v1|lost-b:*b-v1) echo "$result"; return 72 ;;
        bad-b:*b-v1) jq '.managedWarmQueue.scope="foreign"' <<<"$result" ;;
        *) echo "$result" ;;
      esac ;;
    *) return 1 ;;
  esac
}
# Stop at the actual, validated handoff to roster admission. Its own
# interrupted apply and upgrade cases are exercised by roster-test.sh.
roster_preflight() {
  case $scenario in good|saved|pending|retained) ;; *) touch unexpected-handoff; return 1 ;; esac
  local record=$PENDING
  if [[ -e $RECEIPTS ]]; then record=$RECEIPTS; fi
  jq -es --slurpfile want saved 'length == 1 and .[0] == ($want[0] + {version:2})' "$record" >/dev/null
  echo "$scenario" >>accepted
}
bootstrap_preflight
prepare_fleet
