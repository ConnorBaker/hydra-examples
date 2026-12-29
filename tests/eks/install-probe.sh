# shellcheck shell=bash
# The operator's actual installation commands, with disposable local inputs.
set -euo pipefail
umask 077
: "${WRITER:?}" "${IMAGE:?}"
STATE_DIR=/run/installation
NS=hydra-fleet
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
KUBE=(k3s kubectl)
KCTL=("${KUBE[@]}" -n "$NS")
source "$EKS_FILES/deploy.sh"
CLUSTER=k3s
ENDPOINT=$("${KUBE[@]}" config view --minify -o jsonpath='{.clusters[0].cluster.server}')
export HYDRA_CONTROL='{"control_cpu_targets":null}' HYDRA_WARM='[]' HYDRA_STAGING='{"url":""}'
export HYDRA_RENDER='{"builder_pools":null,"shared_evaluation":true,"cache":null,"hostname":"","certificate_arn":"","zones":["az-a","az-b"]}'
if [[ $1 == prepare ]]; then
  create_namespace
else
  DB_BINDING=$(<"$STATE_DIR/database.started")
  check_namespace
fi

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
  ov=$(helper_overrides "$name" "$IMAGE" hydra-cache-reader root stdin hydra-postgres-receiver recover-cache "$3" |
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
check_sources
SIGNING_KEY=$STATE_DIR/cache-key
cache_key=$(nix key convert-secret-to-public < "$STATE_DIR/cache-key")
staging_key=$(nix key convert-secret-to-public < "$STATE_DIR/staging-key")
BINDINGS=$(jq -cn --argjson cache "$CACHE" --arg writer "$WRITER" \
  --arg cacheKey "$cache_key" --arg stagingKey "$staging_key" \
  --arg revision "$HYDRA_REVISION" --arg controller "$IMAGE" --arg worker "$WORKER_IMAGE" '
  {cache:$cache,writer:$writer,cacheKey:$cacheKey,stagingKey:$stagingKey,release:{$revision,$controller,$worker}}')

stage_credentials
stage_secret hydra-postgres-receiver "--from-file=pg_service.conf=$RECEIVER_CONF" "--from-file=ca.pem=$TLS_CA"
stage_secret hydra-staging-key "--from-file=signing-key=$STATE_DIR/staging-key"
stage_secret hydra-cache-credentials "--from-file=credentials=$STATE_DIR/publisher"
stage_secret hydra-cache-reader-credentials "--from-file=credentials=$STATE_DIR/receiver"

prepare_install
# Stop at the real checkpoint, before roster dispatch or activation.
if [[ $1 == prepare ]]; then exit 0; fi

export HYDRA_RECORD
WORKERS_JSON=$(nix_eval '
  f.mkBuilders (r.bindings.cache // {
    workerImage = getEnv "WORKER_IMAGE";
    receiptA = r.receipt_a;
    advertisedDerivationCaches.builder = f.stagingUrl;
    trustedPublicKeys = [ r.bindings.stagingKey ];
    cacheCredentialsSecret = "hydra-cache-credentials";
  })')
install_rosters
confirm_staged_fleet
install_foundation
activate_fleet
