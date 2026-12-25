# Exercise the installer's identity gate against the real rendered objects.
set -euo pipefail
source "$1"
STATE_DIR=$PWD
RECEIPTS=$2
objects=$3
KCTL=(cluster)
cluster() {
  case "$*" in
    'get deployments -o json') jq "$change" deployments.json ;;
    'get configmap '*'-o json') jq -e --arg cm "$3" '.[] | select(.kind == "ConfigMap" and .metadata.name == $cm)' "$objects" ;;
    *) echo "unexpected operation: $*" >&2; exit 1 ;;
  esac
}
jq '{items: [.[] | select(.kind == "Deployment") |
      .metadata.uid = ("uid-" + (.metadata.name | ltrimstr("worker-")))]}' "$objects" > deployments.json
change=.
check_worker_set # Legacy: scaler present, no local UID checkpoint yet.
jq -ne --argjson uids "$EXPECTED_UIDS" '$uids == {"worker-a":"uid-a","worker-b":"uid-b"}' >/dev/null
reject() {
  local change=$1
  if check_worker_set 2>refusal; then echo "accepted $change" >&2; exit 1; fi
  grep -Fq "$2" refusal || { cat refusal >&2; exit 1; }
}
worker='(.items[] | select(.metadata.name == "worker-a"))'
replace="$worker.metadata.uid = \"replacement\""
no_scaler='del(.items[] | select(.metadata.name == "scaler"))'
reject "$replace" 'do not match the installed scaler'
reject "$worker.spec.replicas = 2" 'Mismatched worker Deployment'
reject "$worker.metadata.annotations[\"hydra.io/scope\"] = \"other\"" 'Mismatched worker Deployment'
reject "$worker.spec.template.metadata.labels[\"hydra.io/claimant\"] = \"20\"" 'Mismatched worker Deployment'
reject "del($worker)" 'roster is incomplete'
reject "$no_scaler | $replace" 'Missing both'
check_worker_set
printf '%s\n' "$EXPECTED_UIDS" > worker-deployments.json
change=$no_scaler
check_worker_set # A lost scaler can be replaced with the same workers.
reject "$no_scaler | $replace" 'differ from the saved UIDs'
