# shellcheck shell=bash
# Only the node-free release test supplies this isolated cluster.
set -euo pipefail
[[ $PWD == "${NIX_BUILD_TOP:?}/$1" && $KUBECONFIG == "$PWD/config" ]]
STATE_DIR=$PWD RECEIPTS=$HYDRA_RECORD
KCTL=(kubectl --context trial -n hydra-fleet)
# shellcheck source=examples/eks-fleet/deploy.sh
source "$EKS_FILES/deploy.sh"
check_worker_set
if [[ $2 == check ]]; then exit 0; fi
WORKERS_JSON=$(cat)
apply_builders preflight
if [[ $2 == race ]]; then
  # Use the real kubectl for *both* calls. Race the live patch, not its
  # preview, with an HPA-like scale change to this same Deployment UID.
  kubectl() {
    if [[ ${5-} == patch && ${7-} == worker-a && ${11-} != --dry-run=server ]]; then
      command kubectl "${@:1:4}" scale deployment/worker-a --replicas=1 >&2
    fi
    command kubectl "$@"
  }
fi
apply_builders
