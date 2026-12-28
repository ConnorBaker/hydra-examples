# shellcheck shell=bash
# The operator's actual installation commands, with disposable local inputs.
set -euo pipefail
umask 077
: "${WRITER:?}" "${IMAGE:?}"
STATE_DIR=/run/installation
KCTL=(k3s kubectl -n hydra-fleet)
FLEET_OBJECT=$EKS_FILES/fleet-object.jq
source "$EKS_FILES/db-credentials.sh"
source "$EKS_FILES/helper.sh"
source "$EKS_FILES/installation.sh"

nix_eval() {
  nix --extra-experimental-features nix-command eval --store dummy:// --impure --json --expr "
    let
      inherit (builtins) fromJSON readFile getEnv;
      f = import $EKS_RENDERER { lib = import $NIX_LIB; installer = true; sharedEvaluation = true; };
      image = getEnv \"IMAGE\";
      r = fromJSON (readFile (getEnv \"HYDRA_RECORD\"));
    in $1"
}

control_install() {
  HYDRA_CONTROL='{"control_cpu_targets":null}' python3 -I -B "$EKS_FILES/control-install.py" \
    "$1" "$EKS_FILES/control-capacity.json" "${KCTL[@]}"
}

rollout() {
  local role
  for role in "$@"; do
    "${KCTL[@]}" rollout status "deployment/$role" --timeout=180s
  done
}

RECEIPTS=$STATE_DIR/fleet-receipts.json
if [[ $1 == recover ]]; then
  # A new issuer Pod and empty local store per trigger. Mount only the
  # read-only Garage credentials in place of an AWS service account role.
  profile=$(HYDRA_RECORD=$RECEIPTS LANE=$2 nix_eval '
    f.recoveryConfig (r.bindings.cache // {
      receipt = builtins.getAttr ("receipt_" + getEnv "LANE") r;
      trustedPublicKey = r.bindings.cacheKey;
      directory = "/tmp/recovery";
    })')
  name=hydra-recover-$2
  ov=$(helper_overrides "$name" "$IMAGE" hydra-cache-reader root stdin hydra-postgres-control recover-cache "$3" |
    jq -ce '.spec.volumes += [{name:"s3-reader",secret:{secretName:"hydra-cache-reader-credentials",
      defaultMode:256,items:[{key:"credentials",path:"credentials"}]}}] |
      .spec.containers[0] |= (.volumeMounts += [{name:"s3-reader",mountPath:"/run/hydra/s3-reader",readOnly:true}] |
        .env = [{name:"AWS_SHARED_CREDENTIALS_FILE",value:"/run/hydra/s3-reader/credentials"},
                {name:"AWS_CONFIG_FILE",value:"/dev/null"},{name:"AWS_EC2_METADATA_DISABLED",value:"true"}])')
  exec "${KCTL[@]}" run "$name" --rm -i --quiet --restart=Never "--image=$IMAGE" "--overrides=$ov" <<< "$profile"
fi

[[ $1 == prepare || $1 == resume ]]
require_unstarted_fleet
if [[ $1 == prepare ]]; then
  for key in cache staging; do
    nix key generate-secret --key-name "k3s-$key-1" > "$STATE_DIR/$key-key"
  done
fi
SOURCES=$(run_helper hydra-fleet-sources "$IMAGE" '' nonroot nostdin '' sources-v2 |
  python3 -I -B "$EKS_FILES/sources.py" "$EVALUATION_ARGS")
cache_key=$(nix key convert-secret-to-public < "$STATE_DIR/cache-key")
staging_key=$(nix key convert-secret-to-public < "$STATE_DIR/staging-key")
BINDINGS=$(jq -cn --argjson cache "$CACHE" --arg writer "$WRITER" \
  --arg cacheKey "$cache_key" --arg stagingKey "$staging_key" '$ARGS.named')

tmp=$(mktemp -d)
owns_bootstrap=false
cleanup() {
  rm -rf "$tmp"
  if [[ $owns_bootstrap == true ]]; then
    "${KCTL[@]}" delete secret hydra-postgres-bootstrap --ignore-not-found
  fi
}
trap cleanup EXIT
pending_secrets=()
render_db_services
for role in "${db_roles[@]}"; do
  stage_secret "hydra-postgres-$role" "--from-file=pg_service.conf=$tmp/pg-$role.conf" "--from-file=ca.pem=$TLS_CA"
done
stage_secret hydra-cache-key "--from-file=signing-key=$STATE_DIR/cache-key"
stage_secret hydra-staging-key "--from-file=signing-key=$STATE_DIR/staging-key"
stage_secret hydra-cache-credentials "--from-file=credentials=$STATE_DIR/publisher"
stage_secret hydra-cache-reader-credentials "--from-file=credentials=$STATE_DIR/receiver"

bootstrap_preflight
check_worker_set
cat "$tmp/pg-control.conf" "$tmp/pg-eval-a.conf" "$tmp/pg-eval-b.conf" > "$tmp/pg-bootstrap.conf"
"${KCTL[@]}" create secret generic hydra-postgres-bootstrap \
  "--from-file=pg_service.conf=$tmp/pg-bootstrap.conf" "--from-file=ca.pem=$TLS_CA"
owns_bootstrap=true
prepare_fleet
"${KCTL[@]}" delete secret hydra-postgres-bootstrap
owns_bootstrap=false
# Stop at the real checkpoint, before roster dispatch or activation.
if [[ $1 == prepare ]]; then exit 0; fi

# Capture each render *before* dispatch. Even a valid JSON prefix does
# not authorize a write if the renderer then exits unsuccessfully.
export HYDRA_RECORD=$PENDING
WORKERS_JSON=$(nix_eval '
  f.mkBuilders (r.bindings.cache // {
    workerImage = getEnv "WORKER_IMAGE";
    receiptA = r.receipt_a;
    advertisedDerivationCaches.builder = f.stagingUrl;
    trustedPublicKeys = [ r.bindings.stagingKey ];
    cacheCredentialsSecret = "hydra-cache-credentials";
  })')
apply_builders preflight
evaluators=$(nix_eval 'f.mkEvaluators { inherit image; inherit (r) authorities sources; zones = ["az-a" "az-b"]; }')
control_install preflight <<< "$evaluators"
foundation=$(nix_eval 'f.mkFoundation { inherit image; }')
for secret in "${pending_secrets[@]}"; do
  "${KCTL[@]}" create -f "$secret"
done
complete_fleet
confirm_staged_fleet
control_install apply <<< "$foundation"
rollout highs staging-cache
control_install apply <<< "$evaluators"
rollout eval-a eval-b
apply_builders
controls=$(HYDRA_RECORD=$RECEIPTS HYDRA_UIDS=$DEPLOYMENT_UIDS nix_eval '
  f.mkControlPlane {
    inherit image;
    inherit (r) authorities sources;
    receiptA = r.receipt_a;
    receiptB = r.receipt_b;
    deploymentUids = fromJSON (getEnv "HYDRA_UIDS");
  }')
control_install apply <<< "$controls"
rollout scaler coordinator gateway
