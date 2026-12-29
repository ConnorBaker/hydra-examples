# Exercise the installer's identity gate against the real rendered objects.
set -euo pipefail
source "$1"
STATE_DIR=$PWD
RECEIPTS=$2
objects=$3
KCTL=(cluster)
cluster() {
  case "$*" in
    'get configmaps -o json') jq '{items:[.[]|select(.kind == "ConfigMap")]}' "${maps:-empty}" ;;
    'get replicasets,pods -l hydra.io/autoscale=true -o json') jq -n --argjson pods "${orphans:-[]}" '{items:$pods}' ;;
    'get deployments -o json') jq "$change" deployments.json ;;
    'get configmap '*'-o json') jq -e --arg cm "$3" '.[] | select(.kind == "ConfigMap" and .metadata.name == $cm)' "$objects" ;;
    *) echo "unexpected operation: $*" >&2; exit 1 ;;
  esac
}
jq '{items: [.[] | select(.kind == "Deployment") |
      .metadata.uid = ("uid-" + (.metadata.name | ltrimstr("worker-")))]}' "$objects" > deployments.json
change=.
reject() {
  local change=$1
  if check_worker_set 2>refusal; then echo "accepted $change" >&2; exit 1; fi
  grep -Fq "$2" refusal || { cat refusal >&2; exit 1; }
}
worker='(.items[] | select(.metadata.name == "worker-a"))'
replace="$worker.metadata.uid = \"replacement\""
no_scaler='del(.items[] | select(.metadata.name == "scaler"))'
reject . 'Missing worker UID record'
reject "$no_scaler | $replace" 'Missing worker UID record'
change='del(.items[] | select(.metadata.name != "highs"))'
echo '[]' > empty
check_worker_set # Interrupted before worker creation.
maps=$objects reject "$change" 'Missing worker UID record'
orphans='[{}]' reject "$change" 'Missing worker UID record'
change=.
printf '%s\n' '{"worker-a":"uid-a","worker-b":"uid-b"}' > worker-deployments.json
check_worker_set
reject "$worker.spec.replicas = 2" 'Mismatched worker Deployment'
reject "$worker.metadata.annotations[\"hydra.io/scope\"] = \"other\"" 'Mismatched worker Deployment'
reject "$worker.spec.template.metadata.labels[\"hydra.io/claimant\"] = \"20\"" 'Mismatched worker Deployment'
reject "del($worker)" 'roster is incomplete'
reject "$worker.metadata.uid = \"uid-b\"" 'ambiguous'
# A valid local file does not excuse a contradictory scaler projection.
reject "$worker.metadata.uid = \"other\"" 'differ from the saved UIDs'
sed -i s/uid-a/replacement/ worker-deployments.json
reject "$replace" 'do not match the installed scaler'
sed -i s/replacement/uid-a/ worker-deployments.json
change=$no_scaler
check_worker_set # A lost scaler can be replaced with the same workers.
reject "$no_scaler | $replace" 'differ from the saved UIDs'
