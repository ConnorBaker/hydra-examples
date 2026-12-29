# shellcheck shell=bash
# Exercise the real staged installer up to the public image API. Record the
# actual requests; verify.py checks them independently of the renderer.
set -euo pipefail
umask 077
if [[ $# == 4 ]]; then
  export INSTALLER=$2 RENDERER=$3 LIB=$4
  script=$(realpath "$0")
  capture=$PWD
  accept() { bash "$script" "$1" >log 2>&1 || { cat log >&2; exit 1; }; }
  reject() {
    if bash "$script" "$1" >log 2>&1; then echo "Accepted $1 ($scenario)" >&2; exit 1; fi
    [[ ! -e unexpected-handoff ]] || { echo "Reached roster: $1" >&2; exit 1; }
    if [[ $# == 2 ]]; then grep -Fq "$2" log || { cat log >&2; exit 1; }; fi
  }
  fixture=$(realpath "$1")
  dir=$(mktemp -d)
  trap 'rm -r "$dir"' EXIT
  for shared in false true; do
    export shared
    jq -c --argjson shared "$shared" '(if $shared then .shared else .paired end).eks' "$fixture" >"$dir/case.json"
    for key in live replies saved; do jq -c ".$key" "$dir/case.json" >"$dir/$key"; done
    SOURCES=$(jq -c .sources "$dir/saved")
    BINDINGS=$(jq -c .bindings "$dir/saved")
    export SOURCES BINDINGS
    for scenario in good conflict wrong-host mixed-authority duplicate repeated-field repeated-receipt \
                    transport lost-a lost-b bad-b unexpected-work false-result; do
      mkdir "$dir/$shared-$scenario"
      cd "$dir/$shared-$scenario"
      cp "$dir"/{live,replies,saved} .
      if [[ $scenario == good ]]; then
        printf '{"version":1,"version":2}' >fleet-receipts.json
        reject duplicate-record 'Repeated fleet field'
        mv fleet-receipts.json fleet-receipts.legacy.json
        reject orphan 'Operator state exists without an installation record'
        rm fleet-receipts.legacy.json
        accept good
        printf '%s\n' bootstrap-fleet-{a,b}-v1 | cmp - trace
        for request in a b roster; do cp "sent-$request" "$capture/$shared-$request"; done
        reject pending-image 'original bootstrap image'
        reject pending-work 'Work appeared before roster'
        accept pending
        # A successful original roster command may remain after a lost
        # response. Bind it to the exact pending record, input and image.
        accept retained
        reject retained-other-uid 'Outstanding roster helper'
        rm fleet-roster.started fleet-roster.uid
        cp fleet-receipts.pending.json fleet-receipts.json
        reject conflicting 'Missing or conflicting installation records'
        rm fleet-receipts.pending.json
        accept saved
        reject other-uid 'Conflicting bootstrap Pods'
        reject restarted 'Unconfirmed bootstrap writer'
        reject override 'Unconfirmed bootstrap writer'
        reject running-roster 'Unconfirmed bootstrap writer'
        reject foreign-roster 'Outstanding roster helper'
        reject listing-failed 'Failed deployment read'
        reject paged 'Incomplete deployment listing'
        # A stale backup cannot erase the v2 witness requirement.
        mv fleet-receipts.json current
        jq '.version=1' current >fleet-receipts.json
        reject downgrade 'Unconfirmed bootstrap'
        mv current fleet-receipts.json
        # After successful publication Kubernetes may collect both Pods.
        # The original evidence must still match.
        : >writers
        accept saved
        rm fleet-bootstrap.complete
        reject missing-proof 'Unconfirmed bootstrap'
        [[ $(wc -l <trace) == 2 && $(wc -l <accepted) == 5 ]]
        # Removing all the evidence must not bypass the check, for either
        # filename or format. No writer may be invoked to replace it.
        rm fleet-bootstrap-{a,b}.started fleet-receipts.json
        for file in fleet-receipts.json fleet-receipts.pending.json; do
          for v in 1 2; do
            jq --argjson v "$v" '.version=$v' saved >"$file"
            reject no-proof 'Unconfirmed bootstrap'
          done
          rm "$file"
        done
        [[ $(wc -l <trace) == 2 && ! -e fleet-roster.started ]]
      else
        reject "$scenario"
        if [[ $scenario == repeated-* ]]; then grep -q 'Repeated fleet field' log; fi
        n=$(wc -l <trace)
        [[ -s fleet-bootstrap-a.started ]]
        case $scenario in
          lost-b|bad-b|unexpected-work) [[ $n == 2 && -s fleet-bootstrap-b.started ]] ;;
          *) [[ $n == 1 && ! -e fleet-bootstrap-b.started ]] ;;
        esac
        # Fresh writer Pod may have vanished. A surviving intent alone must
        # preclude replay, even on a second invocation with healthy responses.
        reject retry 'Operator state exists without an installation record'
        [[ $(wc -l <trace) == "$n" && ! -e accepted ]]
        [[ ! -e fleet-receipts.pending.json && ! -e fleet-receipts.json ]]
      fi
    done
  done
  echo 'Staged EKS: both routes, fresh + pending + saved, twelve interrupted or rejected setups each, no repeated writer'
  exit 0
fi

scenario=$1
# shellcheck disable=SC1090
source "$INSTALLER"
# Only the namespace lacks releases. Control installation has its own API tests.
control_install() { [[ $1 == unstarted ]]; }
# shellcheck disable=SC2034  # Variables referenced by the sourced installer.
{
  STATE_DIR=$PWD tmp=$PWD IMAGE=pinned
  if [[ $scenario == pending-image ]]; then IMAGE=other; fi
  KCTL=(api)
}
touch writers roster-pod
api() {
  case "$*" in
    'get configmaps -o json'|'get replicasets,pods -l hydra.io/autoscale=true -o json') echo '{"items":[]}' ;;
    'get deployments -o json')
      if [[ $scenario == paged ]]; then echo '{"metadata":{"continue":"more"},"items":[]}'; return; fi
      echo '{"items":[]}'
      if [[ $scenario == listing-failed ]]; then echo 'Failed deployment read' >&2; return 71; fi ;;
    'get pods -o json')
      if [[ $scenario == retry ]]; then echo '{"items":[]}'; return; fi
      jq -cs --slurpfile roster roster-pod --arg mode "$scenario" '
        if $mode == "other-uid" then .[0].metadata.uid = "other"
        elif $mode == "override" then .[1].spec.containers[0].command = ["/bin/true"]
        elif $mode == "restarted" then .[1].status.containerStatuses[0].restartCount = 1
        elif $mode == "retained-other-uid" then . + ($roster | .[0].metadata.uid="changed")
        elif $mode == "running-roster" then . + ($roster | .[0].status.phase="Running")
        elif $mode == "retained" or $mode == "foreign-roster" then . + $roster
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
  local result lane=${1##*-}
  case $7 in
    sources-v2)
      [[ $scenario != saved && $scenario != pending && $scenario != retained ]] || return 1
      [[ $# == 8 && $5 == nostdin && -z $6 && $8 == bootstrap-staged-v1 ]] || return 1
      echo '{"bootstrap":"staged-v1"}' ;;
    observe-fleet)
      case ${8:-live} in
        fresh) : ;;
        setup-a)
          jq -c 'del(.lanes.b.source, .lanes.b.ledger)' live
          case $scenario in duplicate) echo '{}' ;; transport) return 71 ;; esac ;;
        setup-b)
          if [[ $scenario == pending-work ]]; then echo 'Work appeared before roster' >&2; return 1; fi
          [[ $scenario != unexpected-work ]] || return 1
          cat live ;;
        live) cat live ;;
        *) return 1 ;;
      esac ;;
    bootstrap-fleet-?-v1)
      echo "$7" >>trace
      [[ $# == 8 && -z $3 && $4 == nonroot && $5 == once && $6 == hydra-postgres-bootstrap ]] || return 1
      [[ $1 == hydra-fleet-bootstrap-[ab] && $2 == "$IMAGE" && $7 == "bootstrap-fleet-$lane-v1" ]] || return 1
      cat > "sent-$lane" || return 1
      [[ $(sha256sum < "sent-$lane" | cut -d ' ' -f1) == "$8" ]] || return 1
      jq -e --arg image "$2" --arg cmd "$7" --arg digest "$8" '.image==$image and .args==[$cmd,$digest]' \
        "fleet-bootstrap-$lane.started" >/dev/null || return 1
      jq -nc --arg name "$1" --arg image "$2" --arg cmd "$7" --arg digest "$8" '
        {metadata:{name:$name,uid:("uid-"+$name)},spec:{restartPolicy:"Never",
          containers:[{name:$name,image:$image,args:[$cmd,$digest]}]},
          status:{phase:"Succeeded",containerStatuses:[{name:$name,restartCount:0,
            state:{terminated:{exitCode:0}}}]}}' >>writers || return 1
      if [[ $lane == a ]]; then result=$(jq -c '{authorities,receipt_a}' replies)
      else result=$(jq -c .receipt_b replies); fi
      case "$scenario:$7" in
        repeated-field:*a-v1) printf '{"receipt_a":false,%s\n' "${result#\{}" ;;
        repeated-receipt:*a-v1) printf '%s\n' "${result/\"host\":/\"host\":\"other\",\"host\":}" ;;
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
  if [[ $scenario == good ]]; then
    roster_request "$(realpath "$record")"
    printf '%s\n' "$ROSTER_JSON" >sent-roster
    [[ $(sha256sum <sent-roster | cut -d ' ' -f1) == "$ROSTER_INPUT" ]] || return 1
  fi
  echo "$scenario" >>accepted
}
if [[ $scenario == retained ]]; then
  # Keep the actual request and identity across attempts, not a synthetic digest.
  roster_request "$PWD/fleet-receipts.pending.json"
  echo "$ROSTER_ID" >fleet-roster.started
  echo original-roster >fleet-roster.uid
  jq -cs --argjson guard "$(roster_guard)" --arg input "$ROSTER_INPUT" '
    .[0] | .metadata = {name:"hydra-fleet-roster",uid:"original-roster"} |
    .spec.containers[0] += ($guard + {name:"hydra-fleet-roster",args:["install-rosters",$input]}) |
    .status.containerStatuses[0].name = .metadata.name |
    .status.containerStatuses[0].state.terminated.message = ($input + ":" + $input)' writers >roster-pod
fi
bootstrap_preflight
prepare_fleet
