# shellcheck shell=bash
# Only the node-free release test supplies this isolated cluster.
set -euo pipefail
[[ $PWD == "${NIX_BUILD_TOP:?}/$1" && $KUBECONFIG == "$PWD/config" ]]
STATE_DIR=$PWD RECEIPTS=$HYDRA_RECORD
KCTL=(kubectl --context trial -n hydra-fleet)
# shellcheck source=examples/eks-fleet/deploy.sh
source "$EKS_FILES/deploy.sh"
check_worker_set
trial=$2 fault=${3-}
if [[ $trial == check ]]; then exit 0; fi
WORKERS_JSON=$(cat)
# Alter only the requested real GET. Trace patches outside kubectl's stdout.
exec 3>&1
kubectl() {
  if [[ -n $fault && $5 == get && $6 == Deployment && $7 == worker-a ]]; then
    command kubectl "$@" | jq "$fault"; return
  elif [[ $5 == patch && $7 == worker-a ]]; then
    printf '["%s",%s]\n' "${11:-write}" "${10}" >&3
    if [[ $trial == race && ${11-} != --dry-run=server ]]; then
      command kubectl "${@:1:4}" scale deployment/worker-a --replicas=1 >&2
    fi
  fi
  command kubectl "$@"
}
if [[ $trial != apply ]]; then apply_builders preflight; fi
if [[ $trial != preflight ]]; then apply_builders; fi
