# shellcheck shell=bash
# nix/apps.nix supplies the readonly bindings.
# The docs check can source this file and exercise parse_eks without any
# provider, working directory, configuration or state. Generate usage from
# the same option sets the dispatcher checks, not the other way around.
declare -Ar EKS_REQUIRED=(
  [rds-bootstrap]='--image'
  [db-bootstrap]='--image'
  [install]='--image --worker-image --signing-key'
  [status]=''
  [smoke]='--signing-key'
  [inspect-assignment]='--lane --trigger-id'
  [replan-unused]='--lane --trigger-id --claimant'
  [replan-quiesced]='--lane --trigger-id --claimant --fallback'
  [replan-lost]='--lane --trigger-id --claimant --vanished-pod-uid'
  [recover-cache]='--image --lane --trigger-id --signing-public-key'
)
declare -Ar EKS_OPTIONAL=(
  [install]='--stop-after-roster --staging-cache-url --staging-public-key --staging-netrc --staging-ca'
  [status]='--port --url'
  [smoke]='--image --port --url'
  [replan-unused]='--fallback'
  [replan-quiesced]='--vanished-pod-uid'
  [replan-lost]='--fallback'
)

usage() {
  local cmd option
  local -A values=(
    [--image]=DIGEST [--worker-image]=DIGEST [--signing-key]=PATH [--lane]='{a|b}'
    [--trigger-id]=ID [--claimant]=C [--fallback]=C [--vanished-pod-uid]=UID
    [--port]=18080 [--url]=HTTPS_URL [--signing-public-key]=KEY [--staging-cache-url]=URL
    [--staging-public-key]=KEY [--staging-netrc]=PATH [--staging-ca]=PATH
  )
  echo 'Usage: nix run .#deploy-eks-fleet -- --context CTX [--cloud azure|gcp] [--state-dir DIR] COMMAND [ARGS...]'
  if [[ ${1:-2} != 0 ]]; then exit 2; fi
  for cmd in "${!EKS_REQUIRED[@]}"; do
    printf '  %s' "$cmd"
    for option in ${EKS_REQUIRED[$cmd]}; do printf ' %s %s' "$option" "${values[$option]}"; done
    for option in ${EKS_OPTIONAL[$cmd]-}; do printf ' [%s%s]' "$option" "${values[$option]:+ ${values[$option]}}"; done
    echo
  done
  echo 'AKS/GKE: supply --cloud and --state-dir, use db-bootstrap and include --image for smoke.'
  echo 'Use --port for local forwarding or --url for an HTTPS origin, not both.'
  echo 'External staging requires both --staging-cache-url and --staging-public-key.'
  exit 0
}

parse_eks() {
  local option allowed='--context --state-dir --cloud' value
  local -A seen=()
  CMD=''
  while (($#)); do
    option=$1; shift
    if [[ $option != -* ]]; then
      [[ -z $CMD && $option =~ ^[a-z-]+$ ]] || usage >&2
      [[ -n ${EKS_REQUIRED[$option]+set} ]] || usage >&2
      CMD=$option
      allowed="${EKS_REQUIRED[$CMD]} ${EKS_OPTIONAL[$CMD]-}"
      continue
    fi
    case "$option" in
      --adopt-legacy) echo 'Fresh installation required; cannot adopt legacy workloads.' >&2; exit 2 ;;
      --repair-legacy-passwords) echo 'Legacy password repair is unsupported.' >&2; exit 2 ;;
    esac
    [[ $option =~ ^--[a-z-]+$ && " $allowed " == *" $option "* ]] || usage >&2
    if [[ $option == --stop-after-roster ]]; then
      value=true
    else
      [[ $# -gt 0 && $1 != --* ]] || usage >&2
      value=$1; shift
      if [[ $option == --image || $option == --worker-image ]]; then
        [[ $value =~ ^[^@[:space:]]+@sha256:[0-9a-f]{64}$ ]] || {
          echo "$option must be an immutable digest" >&2; exit 1; }
      fi
      [[ -n $value ]] || usage >&2
    fi
    if [[ -n ${seen[$option]+set} ]]; then
      echo "Expected at most one $option." >&2
      if [[ $CMD == smoke && $option == --image ]]; then exit 1; fi
      exit 2
    fi
    seen[$option]=$value
  done
  [[ -n $CMD && -n ${seen[--context]-} ]] || usage >&2
  for option in ${EKS_REQUIRED[$CMD]}; do [[ -n ${seen[$option]-} ]] || usage >&2; done
  CONTEXT=${seen[--context]} STATE_DIR=${seen[--state-dir]-.aws-local/eks-fleet}
  IMAGE=${seen[--image]-} WORKER_IMAGE=${seen[--worker-image]-}
  CLOUD=${seen[--cloud]-}
  if [[ -n $CLOUD ]]; then
    [[ $CLOUD =~ ^(azure|gcp)$ && -n ${seen[--state-dir]-} && $CMD != rds-bootstrap ]] || usage >&2
    [[ $CMD != smoke || -n $IMAGE ]] || usage >&2
  elif [[ $CMD == db-bootstrap ]]; then usage >&2; fi
  SIGNING_KEY=${seen[--signing-key]-} PUB=${seen[--signing-public-key]-}
  STOP_AFTER_ROSTER=${seen[--stop-after-roster]-false}
  STAGING_URL=${seen[--staging-cache-url]-} STAGING_PUB=${seen[--staging-public-key]-}
  STAGING_NETRC=${seen[--staging-netrc]-} STAGING_CA=${seen[--staging-ca]-}
  PORT=${seen[--port]-18080} BASE_URL=${seen[--url]-}
  LANE=${seen[--lane]-} TID=${seen[--trigger-id]-}
  CLAIMANT=${seen[--claimant]-} FALLBACK=${seen[--fallback]-} UID_VAL=${seen[--vanished-pod-uid]-}
  [[ -z $LANE || $LANE == a || $LANE == b ]] || usage >&2
  [[ $PORT =~ ^[1-9][0-9]{0,4}$ && $PORT -le 65535 ]] || usage >&2
  if [[ -n $BASE_URL ]]; then
    # A remote HTTPS origin replaces the local port forward. A base path,
    # query, or fragment would change the meaning of the routes below.
    local label='[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?' host=${BASE_URL#https://}
    local origin="^$label([.]$label)*(:[1-9][0-9]{0,4})?$"
    host=${host%/}
    [[ -z ${seen[--port]-} && $BASE_URL == https://* && $host =~ $origin ]] || usage >&2
    [[ $host != *:* || ${host##*:} -le 65535 ]] || usage >&2
    BASE_URL=${BASE_URL%/}
  fi
  if [[ -n $STAGING_URL && -z $STAGING_PUB ]]; then
    echo 'Supply --staging-public-key with --staging-cache-url.' >&2; exit 1
  fi
  [[ -n $STAGING_URL || -z $STAGING_PUB$STAGING_NETRC$STAGING_CA ]] || usage >&2
}

install_chart() {
  local release=$1 url=$2 digest=$3 defaults=$4 overrides=$5
  local chart="$tmp/$release.tgz"
  curl -fsSL "$url" -o "$chart" || return
  sha256sum --check --status <<< "$digest  $chart" || {
    echo "$release chart digest mismatch." >&2; return 1; }
  # Let Helm merge the file with a JSON document, not --set expressions.
  helm --kube-context "$CONTEXT" -n kube-system upgrade --install "$release" "$chart" \
    --values "$EKS_FILES/$defaults" --values - --wait --timeout=5m <<< "$overrides"
}

install_addons() {
  local overrides
  overrides=$(jq -cn --arg cluster "$CLUSTER" --arg region "$REGION" '
    {awsRegion:$region, autoDiscovery:{clusterName:$cluster, tags:[
      "k8s.io/cluster-autoscaler/enabled",
      "k8s.io/cluster-autoscaler/\($cluster)",
      "HydraBuilderGroup"
    ]}}') || return
  install_chart hydra-node-autoscaler \
    "https://github.com/kubernetes/autoscaler/releases/download/cluster-autoscaler-chart-9.61.0/cluster-autoscaler-9.61.0.tgz" \
    53a7e45c346626b9d0ff026f3aca9835b67f5abf95afbb9ef1318027ed528779 \
    autoscaler-values.json "$overrides" || return

  if [[ -n "$HOSTNAME" && -n "$CERT_ARN" ]]; then
    overrides=$(jq -cn --arg clusterName "$CLUSTER" --arg region "$REGION" --arg vpcId "$VPC_ID" '$ARGS.named') || return
    install_chart aws-load-balancer-controller \
      "https://aws.github.io/eks-charts/aws-load-balancer-controller-3.8.0.tgz" \
      a221ea52eecf64f9a9006b608c029fc8c263c2a289af035d267a9c57a116aa79 \
      alb-values.json "$overrides"
  fi
}

if [[ ${BASH_SOURCE[0]} != "$0" ]]; then return 0; fi
set -euo pipefail
umask 077

RDS_CA_URL="https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
TF_DIR="examples/eks-fleet"
NS="hydra-fleet"
if [[ $# == 1 && ( $1 == --help || $1 == -h ) ]]; then usage 0; fi
parse_eks "$@"

output=eks_fleet
if [[ -n $CLOUD ]]; then TF_DIR="examples/$CLOUD/fleet"; output=deployment; fi
[[ -f "$TF_DIR/main.tf" ]] || { echo "Run from the repository root." >&2; exit 1; }
SETTINGS=$(tofu -chdir="$TF_DIR" output -json "$output")
jq -es --arg cloud "$CLOUD" '
  length == 1 and (.[0] | (.worker_capacity | type == "object" and length > 0) and
    (.writer | type == "string" and test("^[a-zA-Z0-9.-]+\\z")) and
    (if $cloud == "" then .rds_admin_secret_arn and .vpc_cidr and .provider == null and .cache == null
     else .provider == $cloud and .profile == "kubernetes" and .cache.provider == $cloud and
       .cache.region == .region and .cache.bucket == .cache_bucket and .builder_pools != null and
       .control_cpu_targets != null and .certificate_arn == null and .route53_zone_id == null and
       .rds_admin_secret_arn == null and (.endpoint | startswith("https://")) end))' <<< "$SETTINGS" >/dev/null || {
  echo "Expected a matching grouped cluster from $TF_DIR." >&2; exit 1; }

CLUSTER=$(jq -er .cluster <<< "$SETTINGS")
REGION=$(jq -er .region <<< "$SETTINGS")
REPO=$(jq -er .repository <<< "$SETTINGS")
# Syntax was checked before OpenTofu. Match the repository literally.
check_digest() {
  [[ -z $1 || ${1%@*} == "$REPO" ]] || { echo "$2 must be an immutable digest in $REPO" >&2; exit 1; }
}
check_digest "$IMAGE" --image
check_digest "$WORKER_IMAGE" --worker-image
WRITER=$(jq -er .writer <<< "$SETTINGS")
BUCKET=$(jq -er .cache_bucket <<< "$SETTINGS")
ENDPOINT=$(jq -er .endpoint <<< "$SETTINGS")
VPC_ID=$(jq -er '.vpc_id // ""' <<< "$SETTINGS")

HYDRA_CONTROL=$(jq -ce '{control_cpu_targets,listener_cpu_targets,service_groups,native:(.cache != null)}' <<< "$SETTINGS")
HYDRA_RENDER=$(jq -ce '
  if has("shared_evaluation") and (.shared_evaluation | type != "boolean") then error("Invalid shared_evaluation") end |
  {cache,builder_pools,shared_evaluation:(.shared_evaluation // false),zones,cache_bucket,region,
   hostname:(.hostname // ""),certificate_arn:(.certificate_arn // ""),vpc_cidr}' <<< "$SETTINGS")
export HYDRA_CONTROL HYDRA_RENDER

STATE_DIR=$(realpath -m -- "$STATE_DIR")
KCTL=(kubectl --context "$CONTEXT" -n "$NS")
CONTEXT_SERVER=$(kubectl --context "$CONTEXT" config view --minify -o jsonpath='{.clusters[0].cluster.server}') \
  || { echo "Cannot read Kubernetes context endpoint." >&2; exit 1; }
# AKS kubeconfig can spell the same private HTTPS origin with port 443.
# Neither side may introduce a path, credentials or a non-default port.
[[ $ENDPOINT =~ ^https://[a-zA-Z0-9.-]+(:443)?$ &&
   ( $CONTEXT_SERVER == "${ENDPOINT%:443}" || $CONTEXT_SERVER == "${ENDPOINT%:443}:443" ) ]] \
  || { echo "Kubernetes context does not match Terraform cluster endpoint." >&2; exit 1; }

nix_eval() {
  nix --extra-experimental-features 'nix-command' eval --store dummy:// --impure --json \
    --expr "let
      inherit (builtins) fromJSON getEnv readFile;
      json = name: fromJSON (getEnv name);
      cfg = json \"HYDRA_RENDER\";
      f = import $EKS_RENDERER { installer = true; lib = import $NIX_LIB;
        portable = cfg.cache != null; builderPools = cfg.builder_pools; sharedEvaluation = cfg.shared_evaluation; };
      r = fromJSON (readFile (getEnv \"HYDRA_RECORD\"));
      warmWorkers = json \"HYDRA_WARM\";
      image = getEnv \"IMAGE\";
      optional = value: if value == \"\" then null else value;
      albVpcCidr = if cfg.hostname != \"\" && cfg.certificate_arn != \"\" then cfg.vpc_cidr else null;
    in $1"
}

# Check the native identity before any Secret, database or Pod write. An
# existing installation cannot move to another registry, cache or cluster.
if [[ -n $CLOUD ]]; then
  if [[ -n $IMAGE ]]; then
    IMAGE="$IMAGE" nix_eval 'f.cacheReader { inherit image; cache = cfg.cache; }' >/dev/null
  fi
  for record in "$STATE_DIR"/fleet-receipts{,.pending}.json; do
    if [[ -e $record || -L $record ]]; then
      jq -es --argjson f "$SETTINGS" '
        length == 1 and (.[0].bindings as $b |
          $b.nativeCache == $f.cache and $b.cluster == $f.cluster and $b.endpoint == $f.endpoint and
          $b.writer == $f.writer and $b.repository == $f.repository and $b.account == $f.account)' "$record" >/dev/null || {
        echo 'Different cloud installation or object cache. Restore the original settings.' >&2; exit 1; }
    fi
  done
  if [[ $CMD == db-bootstrap || $CMD == install ]]; then
    if [[ ! -f $STATE_DIR/ca.pem || -L $STATE_DIR/ca.pem ]] ||
        ! openssl x509 -in "$STATE_DIR/ca.pem" -noout -checkend 0 >/dev/null; then
      echo 'Provide the verified PostgreSQL CA bundle in the state directory.' >&2; exit 1
    fi
  fi
fi
mkdir -p "$STATE_DIR"

# Only service bundles get the scaling overlay, never workers.
render_services() {
  nix_eval "let overlay = import $EKS_FILES/control-scaling.nix {
    lib = import $NIX_LIB;
    settings = json \"HYDRA_CONTROL\";
  }; in overlay ($1)"
}
control_install() {
  python3 "$EKS_FILES/control-install.py" "$1" "$EKS_FILES/control-capacity.json" "${KCTL[@]}"
}

# Terraform addresses physical groups, Hydra addresses logical slots.
# Only the original two-worker output used one min_size per worker.
INVENTORY=$(nix_eval '{ inherit (f) poolFor slots claimants baseline; }' | jq -ce --argjson cfg "$SETTINGS" '
  $cfg.worker_capacity as $capacity |
  if (.slots | length) < 2 then error("Deployment requires at least two logical workers") end |
  if ([.poolFor[]] | unique) != ($capacity | keys) then error("Builder pool mismatch") else . end |
  if $cfg.builder_pools == null then
    .baseline = [$capacity | to_entries[] | select(.value.min_size > 0) | .key]
  elif any($capacity | to_entries[]; .key as $k | .value as $v | $cfg.builder_pools[$k] as $p |
    [$p.min_nodes,$p.max_nodes,$p.warm_workers,$p.worker_slots,$p.capacity_type] !=
    [$v.min_size,$v.max_size,$v.warm_workers,$v.worker_slots,$v.capacity_type])
  then error("Inconsistent builder capacity") else . end')

check_claimants() {
  jq -e --arg c "$CLAIMANT" --arg fallback "$FALLBACK" '
    .claimants | (index($c) != null) and $c != $fallback and
    ($fallback == "" or index($fallback) != null)' <<< "$INVENTORY" >/dev/null || {
      echo 'Expected distinct configured claimant IDs. See status.' >&2; exit 1; }
}

operation_for() {
  jq -er --arg c "$1" '
    [.slots[] | select(.claimant == $c) | .operation] |
    select(length == 1) | .[0] | select(type == "string" and test("^[0-9]+$"))' <<< "$INVENTORY"
}

inspect_assignment() {
  local observed
  # Bound the complete bracketed read as well as each database statement.
  if ! observed=$("${KCTL[@]}" exec "$POD" -c scheduler -- /bin/timeout --kill-after=2s 30s \
        /bin/hydra-scheduler-postgres inspect-assignment-managed-warm-group \
        "/run/hydra/config/lane-$LANE-schedule.json" "$TID" --single-selection |
      python3 "$EKS_FILES/replan.py" inspect "$1" "$LANE" "$TID" "${2:-}" "${3:-}" "${4:-}" "${5:-}"); then
    echo 'Cannot verify grant. No retirement sent.' >&2
    return 1
  fi
  printf '%s\n' "$observed"
}

run_retirement() {
  local operation="" reply current expected
  current=$(operation_for "$CLAIMANT")
  expected=$(inspect_assignment "$1" "$CLAIMANT" "$current" "${2:-}" "$FALLBACK")
  if [[ -n "$FALLBACK" ]]; then
    operation=$(operation_for "$FALLBACK")
  fi
  # Keep pipefail and withhold success even if the connection fails
  # *after* printing a syntactically complete replacement response.
  if ! reply=$("${KCTL[@]}" exec "$POD" -c scheduler -- "${args[@]}" |
      python3 "$EKS_FILES/replan.py" check "$1" "$FALLBACK" "$operation" "$expected"); then
    echo 'Unconfirmed replan. Check the original request and ledger; do not blindly retry.' >&2
    exit 1
  fi
  printf '%s\n' "$reply"
}

ensure_ca() {
  if [[ ! -s "$STATE_DIR/ca.pem" ]]; then
    [[ -z $CLOUD ]] || { echo 'Missing database CA.' >&2; return 1; }
    curl -fsS "$RDS_CA_URL" -o "$STATE_DIR/ca.pem.new"
    mv "$STATE_DIR/ca.pem.new" "$STATE_DIR/ca.pem"
  fi
}

delete_owned() {
  # A name is not proof of ownership. Check the UID on the DELETE itself.
  local options
  options=$(jq -cen --arg uid "$3" 'select($uid != "") |
    {apiVersion:"v1",kind:"DeleteOptions",preconditions:{uid:$uid}}') || return 1
  "${KCTL[@]}" delete --raw="/api/v1/namespaces/$NS/$1/$2" -f - <<< "$options" >/dev/null
}

source "$EKS_FILES/db-credentials.sh"
source "$EKS_FILES/helper.sh"
readonly FLEET_OBJECT="$EKS_FILES/fleet-object.jq"
source "$EKS_FILES/installation.sh"

# Namespace names and writer endpoints can be reused. Capture the UID from
# CREATE, never from a later GET. Exclude concurrent namespace administration:
# a GET cannot fence replacement after the check.
namespace_binding() {
  jq -ces --arg ns "$NS" --arg writer "$WRITER" --arg cluster "$CLUSTER" --arg endpoint "$ENDPOINT" '
    select(length == 1) | .[0] |
    select(.kind == "Namespace" and .metadata.name == $ns and .metadata.deletionTimestamp == null and
      .status.phase == "Active" and (.metadata.uid | type == "string" and test("^[a-zA-Z0-9-]+$"))) |
    {writer:$writer,cluster:$cluster,endpoint:$endpoint,namespace:$ns,uid:.metadata.uid}'
}

check_namespace() {
  local live
  if ! live=$(kubectl --context "$CONTEXT" get namespace "$NS" -o json | namespace_binding) ||
      [[ $live != "$DB_BINDING" ]]; then
    echo 'Missing, terminating or changed fleet namespace.' >&2; return 1
  fi
}

case "$CMD" in
  rds-bootstrap|db-bootstrap|status) ;;
  *)
    for record in "$STATE_DIR"/database.{started,complete}; do
      [[ -f $record && ! -L $record && -s $record ]] || {
        echo 'Unconfirmed database bootstrap. Restore the original namespace receipts.' >&2; exit 1; }
    done
    DB_BINDING=$(<"$STATE_DIR/database.started")
    [[ $DB_BINDING == "$(<"$STATE_DIR/database.complete")" ]] || {
      echo 'Conflicting database bootstrap receipts.' >&2; exit 1; }
    check_namespace ;;
esac

# Check the immutable reader before either new submission or recovery. A
# replacement Secret with the same name does not identify the original login.
READER_DB=hydra-postgres-control
if [[ -n $CLOUD && ( $CMD == smoke || $CMD == recover-cache ) ]]; then
  READER_DB=hydra-postgres-receiver
  pin=$STATE_DIR/receiver.uid
  if [[ ! -f $pin || -L $pin || ! $(<"$pin") =~ ^[a-zA-Z0-9-]+$ ]] ||
      ! "${KCTL[@]}" get secret "$READER_DB" -o json |
      jq -es --arg uid "$(<"$pin")" 'length == 1 and (.[0] |
        .metadata.uid == $uid and .metadata.deletionTimestamp == null and .immutable == true and
        .type == "Opaque" and (.data | keys) == ["ca.pem","pg_service.conf"])' >/dev/null; then
    echo 'Missing or changed immutable recovery login. Check receiver.uid before dispatch.' >&2; exit 1
  fi
fi

check_portable_image() {
  [[ -n $CLOUD ]] || return 0
  run_helper hydra-fleet-portable "$IMAGE" '' nonroot nostdin '' sources-v2 cloud-store-v1 |
    fleet_object | jq -e '. == {cloud:"cloud-store-v1"}' >/dev/null || {
      echo 'Expected cloud-fleet-image with portable Nix and object cache support.' >&2; return 1; }
}

recover_cache() {
  local lane=$1 tid=$2 profile history reply
  shift 2
  history=$(jq -er --arg lane "$lane" '.[$lane].managedWarmQueue.wireHistory' <<< "$RECOVERY_INPUTS")
  profile=$(HYDRA_RECEIPTS="$RECOVERY_INPUTS" HYDRA_PUB="$PUB" nix_eval "
    f.recoveryConfig {
      receipt = (json \"HYDRA_RECEIPTS\").${lane};
      cacheBucket = cfg.cache_bucket;
      inherit (cfg) region;
      cacheUrl = if cfg.cache != null then \"http://127.0.0.1:18082/cache\" else null;
      trustedPublicKey = getEnv \"HYDRA_PUB\";
      directory = \"/tmp/recovery\";
    }")
  # A complete-looking line followed by a transport error is not a receipt.
  reply=$(run_helper hydra-cache-recover "$IMAGE" hydra-cache-reader root stdin "$READER_DB" recover-cache "$tid" <<< "$profile")
  python3 "$SMOKE_CLIENT" recover "$history" "$@" <<< "$reply"
}

gateway_ready() {
  local route
  if [[ -z $BASE_URL ]]; then
    "${KCTL[@]}" port-forward service/gateway "$PORT:8080" >/dev/null 2>&1 &
    PF_PID=$!
    trap 'kill "$PF_PID" 2>/dev/null || true' EXIT
    BASE_URL="http://127.0.0.1:$PORT"
    for _ in $(seq 1 30); do
      kill -0 "$PF_PID" 2>/dev/null || { echo 'Gateway port-forward exited.' >&2; return 1; }
      if curl -fsS "$BASE_URL/api/v1/ready" 2>/dev/null | jq -e '.ready == true' >/dev/null 2>&1; then break; fi
      sleep 2
    done
    kill -0 "$PF_PID" 2>/dev/null || return 1
  fi
  # The load balancer probe accepts any ready jobset. A burst needs both.
  for route in ready jobsets/demo/a/ready jobsets/demo/b/ready; do
    if [[ $CMD == status ]]; then echo "=== Gateway /api/v1/$route ==="; fi
    curl -fsS "$BASE_URL/api/v1/$route" | jq -se 'if length == 1 and .[0].ready == true then .[0] else false end' || {
      echo "Gateway not ready: /api/v1/$route" >&2; return 1; }
  done
}

case "$CMD" in
  rds-bootstrap|db-bootstrap)
    for record in "$STATE_DIR"/{database.started,database.complete,fleet-*,worker-deployments.json,staging-signing-key} \
        "$STATE_DIR"/{.fleet-record.*,.roster.*,.worker-deployments.*}; do
      if [[ -e $record || -L $record ]]; then
        echo 'Existing installation evidence; do not repeat database bootstrap.' >&2; exit 1
      fi
    done
    if [[ -n $CLOUD ]]; then
      admin=$STATE_DIR/admin-password
      [[ -f $admin && ! -L $admin && $(stat -c %a "$admin") == 600 && -O $admin ]] || {
        echo 'Supply a private one-time hydra_admin password file.' >&2; exit 1; }
      ADMIN_PW=$(cat "$admin")
      [[ $ADMIN_PW =~ ^[a-f0-9]{64}$ && $(wc -c < "$admin") == 64 ]] || {
        echo 'Expected exactly 64 lowercase hex characters.' >&2; exit 1; }
    fi
    for role in "${db_roles[@]}"; do
      if [[ -e $STATE_DIR/db-password-$role || -L $STATE_DIR/db-password-$role ]]; then
        prepare_db_passwords install
        echo 'Existing application credentials; do not repeat database bootstrap.' >&2; exit 1
      fi
    done
    # A new namespace excludes existing workloads (including dormant Pods
    # waiting for our Secret). Never apply over a restored namespace.
    DB_BINDING=$(kubectl --context "$CONTEXT" create namespace "$NS" -o json | namespace_binding)
    roster_publish "$STATE_DIR/database.started" "$DB_BINDING"
    # The namespace controller creates the account asynchronously. Admission
    # requires it even for Pods which never mount an API token.
    "${KCTL[@]}" wait --for=create serviceaccount/default --timeout=60s >/dev/null || {
      echo 'Default ServiceAccount unavailable. Preserve the namespace and bootstrap intent.' >&2; exit 1; }
    check_namespace
    check_portable_image
    prepare_db_passwords bootstrap
    ensure_ca
    if [[ -z $CLOUD ]]; then
      SECRET_ARN=$(jq -er .rds_admin_secret_arn <<< "$SETTINGS")
      ADMIN_PW=$(aws --region "$REGION" secretsmanager get-secret-value --secret-id "$SECRET_ARN" --query SecretString --output text | jq -er .password)
    fi
    esc_pgpass() { local v=${1//\\/\\\\}; printf '%s' "${v//:/\\:}"; }
    tmp=$(mktemp -d)
    db_pod=hydra-rds-bootstrap TMP_SECRET=hydra-rds-bootstrap-tmp
    pod_uid='' secret_uid=''
    cleanup_rds() {
      local failed=0
      rm -rf "$tmp" || failed=1
      if [[ -n $secret_uid ]]; then delete_owned secrets "$TMP_SECRET" "$secret_uid" || failed=1; fi
      if [[ -n $pod_uid ]]; then delete_owned pods "$db_pod" "$pod_uid" || failed=1; fi
      if ((failed)); then echo 'Unconfirmed bootstrap cleanup. Revoke access and reconcile temporary resources.' >&2; return 1; fi
    }
    trap cleanup_rds EXIT
    printf '%s:5432:*:hydra_admin:%s\n' "$WRITER" "$(esc_pgpass "$ADMIN_PW")" > "$tmp/pgpass"
    unset ADMIN_PW
    # The Pod cannot start without the mounted Secret. Make it the owner
    # first, so even a lost Secret-create reply permits garbage collection.
    created=$(bootstrap_pod "$EKS_FILES/bootstrap-login.sh" |
      "${KCTL[@]}" create -f - -o jsonpath='{.metadata.uid}') || {
      echo 'Bootstrap Pod creation unconfirmed. Reconcile before proceeding.' >&2; exit 1; }
    [[ $created =~ ^[a-zA-Z0-9-]+$ ]] || { echo 'Missing bootstrap Pod UID.' >&2; exit 1; }
    pod_uid=$created
    check_namespace
    created=$(bootstrap_secret |
      "${KCTL[@]}" create -f - -o jsonpath='{.metadata.uid}' 2>/dev/null) || {
      echo 'Bootstrap Secret creation unconfirmed. Revoke access and reconcile.' >&2; exit 1; }
    [[ $created =~ ^[a-zA-Z0-9-]+$ ]] || { echo 'Missing bootstrap Secret UID.' >&2; exit 1; }
    secret_uid=$created
    "${KCTL[@]}" wait "pod/$db_pod" --timeout=330s --for=jsonpath='{.status.phase}'=Succeeded -o json |
      jq -es --arg uid "$pod_uid" 'length == 1 and (.[0] |
        .metadata.uid == $uid and .metadata.deletionTimestamp == null and
        .status.phase == "Succeeded" and (.status.containerStatuses | length == 1 and
          .[0].name == "bootstrap" and .[0].restartCount == 0 and .[0].state.terminated.exitCode == 0))' >/dev/null || {
      echo 'Database bootstrap failed or unconfirmed. Revoke access, reconcile with DBA; do not retry.' >&2; exit 1; }
    trap - EXIT
    cleanup_rds
    check_namespace
    roster_publish "$STATE_DIR/database.complete" "$DB_BINDING"
    echo "Bootstrapped least-privilege roles (hydra_control, hydra_worker, hydra_eval_a, hydra_eval_b) and all 7 PostgreSQL databases."
    ;;

  install)
    # Older outputs could promise multiple logical workers but cap
    # their physical pool at one node. Keep inspection/recovery usable.
    jq -e '.builder_pools == null or ([.builder_pools[].max_nodes] | add) >= 2' <<< "$SETTINGS" >/dev/null || {
      echo 'Installation requires capacity for at least two builder nodes.' >&2; exit 1; }
    if jq -e '.listener_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
      if [[ -z "$STAGING_URL" || -z "$STAGING_PUB" ]] || ! jq -e '.control_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
        echo 'Listener growth requires elastic controls and external staging with a pinned key.' >&2
        exit 1
      fi
      HYDRA_STAGING_URL="$STAGING_URL" HYDRA_STAGING_PUB="$STAGING_PUB" control_install check-staging
    fi
    if jq -e '.control_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
      # Check the overlay and metrics API before bootstrap can create a
      # history. A node sample isn't proof that an HPA has Pod metrics;
      # also require ScalingActive from each HPA after rollout.
      render_services '{ items = []; }' >/dev/null
      "${KCTL[@]}" get --raw /apis/metrics.k8s.io/v1beta1/nodes | jq -es '
        length == 1 and (.[0] | .kind == "NodeMetricsList" and
        any(.items[]; .usage.cpu | type == "string" and length > 0))' >/dev/null || {
          echo 'Expected a working resource metrics API before enabling control autoscaling.' >&2; exit 1; }
    fi
    if [[ $STOP_AFTER_ROSTER == true ]]; then
      require_unstarted_fleet
    fi
    [[ -r "$SIGNING_KEY" ]] || { echo "Missing readable --signing-key" >&2; exit 1; }
    prepare_db_passwords install
    check_portable_image
    # Both sides must opt in. The helper gets no database credentials.
    # A fresh v1 bootstrap would otherwise create incompatible journals
    # before the v2 installation check could reject the ledger policy.
    if ! SOURCES=$(run_helper hydra-fleet-sources "$IMAGE" "" nonroot nostdin "" sources-v2 |
      python3 "$EKS_FILES/sources.py" "$EVALUATION_ARGS"); then
      echo 'Expected a registration-v2 control image before bootstrap.' >&2
      exit 1
    fi
    ensure_ca

    HOSTNAME=$(jq -r '.hostname // ""' <<< "$SETTINGS")
    CERT_ARN=$(jq -r '.certificate_arn // ""' <<< "$SETTINGS")
    ZONE_ID=$(jq -r '.route53_zone_id // ""' <<< "$SETTINGS")

    # rds-bootstrap owns namespace creation. Never update workloads,
    # install charts or publish permanent Secrets until admission passes.
    tmp=$(mktemp -d)
    bootstrap_uid=''
    cleanup_install() {
      rm -rf "$tmp"
      if [[ -n $bootstrap_uid ]]; then
        delete_owned secrets hydra-postgres-bootstrap "$bootstrap_uid" || echo 'Reconcile the temporary bootstrap Secret before retrying.' >&2
      fi
    }
    trap cleanup_install EXIT
    pending_secrets=()
    render_db_services
    for role in "${db_roles[@]}"; do
      name=hydra-postgres-$role
      stage_secret "$name" "--from-file=pg_service.conf=$tmp/pg-$role.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem"
    done
    CACHE_PUB=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$SIGNING_KEY")
    stage_secret hydra-cache-key "--from-file=signing-key=$SIGNING_KEY"
    INPUT_SECRET="null"; INPUT_CA_SECRET="null"
    if [[ -n "$STAGING_URL" ]]; then
      if [[ -n "$STAGING_NETRC" ]]; then
        stage_secret hydra-input-cache-netrc "--from-file=netrc=$STAGING_NETRC"
        INPUT_SECRET='"hydra-input-cache-netrc"'
      fi
      if [[ -n "$STAGING_CA" ]]; then
        stage_secret hydra-input-cache-ca "--from-file=ca.crt=$STAGING_CA"
        INPUT_CA_SECRET='"hydra-input-cache-ca"'
      fi
    else
      if [[ ! -e "$STATE_DIR/staging-signing-key" ]]; then
        existing=$("${KCTL[@]}" get secret hydra-staging-key --ignore-not-found -o name)
        if [[ -n $existing || -e $STATE_DIR/fleet-receipts.json || -e $STATE_DIR/fleet-receipts.pending.json ]]; then
          echo 'Restore the original staging signing key before reinstalling.' >&2; exit 1
        fi
        (set -o noclobber; nix --extra-experimental-features nix-command key generate-secret --key-name "$CLUSTER-staging-1" > "$STATE_DIR/staging-signing-key")
      fi
      STAGING_PUB=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$STATE_DIR/staging-signing-key")
      stage_secret hydra-staging-key "--from-file=signing-key=$STATE_DIR/staging-signing-key"
    fi

    # Pin the profile and node groups, not the tunable CPU targets.
    # Omit the binding entirely for pre-existing fixed-size fleets.
    BINDINGS=$(jq -ce --arg cacheKey "$CACHE_PUB" --arg stagingKey "$STAGING_PUB" \
      --arg url "$STAGING_URL" --argjson netrc "$INPUT_SECRET" --argjson ca "$INPUT_CA_SECRET" '
      {cluster,endpoint,region,writer,cache_bucket,cacheKey:$cacheKey,
       staging:{key:$stagingKey,url:$url,netrc:$netrc,ca:$ca}} +
      (if .cache != null then {nativeCache:.cache,account,repository} else {} end) +
      (if .control_cpu_targets == null then {} else
         {controlScaling:{profile:(if .listener_cpu_targets == null then "cpu-v1" else "grow-listeners-v1" end),groups:.service_groups}} end)' <<< "$SETTINGS")
    bootstrap_preflight
    # Check the original worker bindings before granting temporary access,
    # then sample again inside prepare_fleet. Neither read is a lock.
    RECEIPTS=$STATE_DIR/fleet-receipts.json
    check_worker_set
    cat "$tmp/pg-control.conf" "$tmp/pg-eval-a.conf" "$tmp/pg-eval-b.conf" > "$tmp/pg-bootstrap.conf"
    check_namespace
    created=$("${KCTL[@]}" create secret generic hydra-postgres-bootstrap \
      "--from-file=pg_service.conf=$tmp/pg-bootstrap.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem" \
      -o jsonpath='{.metadata.uid}' 2>/dev/null) || {
      echo 'Unconfirmed bootstrap Secret. Reconcile before retrying.' >&2; exit 1; }
    [[ $created =~ ^[a-zA-Z0-9-]+$ ]] || { echo 'Missing bootstrap Secret UID.' >&2; exit 1; }
    bootstrap_uid=$created
    prepare_fleet
    delete_owned secrets hydra-postgres-bootstrap "$bootstrap_uid"
    bootstrap_uid=''
    HYDRA_RECORD=$RECEIPTS
    if [[ -e $PENDING ]]; then HYDRA_RECORD=$PENDING; fi
    HYDRA_WARM=$(jq -c .baseline <<< "$INVENTORY")
    HYDRA_STAGING=$(jq -ce .staging <<< "$BINDINGS")
    export HYDRA_RECORD HYDRA_WARM HYDRA_STAGING IMAGE WORKER_IMAGE
    WORKERS_JSON=$(nix_eval '
      let staging = json "HYDRA_STAGING";
      in f.mkBuilders {
        workerImage = getEnv "WORKER_IMAGE";
        nativeCache = cfg.cache; cacheImage = image;
        receiptA = r.receipt_a;
        cacheBucket = cfg.cache_bucket;
        inherit (cfg) region;
        inherit warmWorkers;
        advertisedDerivationCaches.builder = if staging.url == "" then f.stagingUrl else staging.url;
        trustedPublicKeys = [ staging.key ];
        inputCacheSecret = staging.netrc;
        inputCacheCaSecret = staging.ca;
      }')
    apply_builders preflight
    EVALUATORS_JSON=$(render_services 'f.mkEvaluators { inherit image; inherit (r) authorities sources; inherit (cfg) zones; }')
    control_install preflight <<< "$EVALUATORS_JSON"
    check_namespace
    for secret in "${pending_secrets[@]}"; do
      "${KCTL[@]}" create -f "$secret" >/dev/null
    done
    complete_fleet
    if [[ $STOP_AFTER_ROSTER == true ]]; then
      confirm_staged_fleet
      echo 'Rosters witnessed. No workloads started. Keep ingress fenced and independently verify the unused history.'
      exit 0
    fi

    render_services 'f.mkFoundation {
      inherit image albVpcCidr; nativeCache = cfg.cache; includeBuiltInStaging = (json "HYDRA_STAGING").url == "";
    }' | control_install apply
    if [[ -z $CLOUD ]]; then install_addons; fi

    "${KCTL[@]}" rollout status deployment/highs --timeout=600s
    if [[ -z $STAGING_URL ]]; then "${KCTL[@]}" rollout status deployment/staging-cache --timeout=600s; fi

    control_install apply <<< "$EVALUATORS_JSON"
    "${KCTL[@]}" rollout status deployment/eval-a --timeout=600s
    "${KCTL[@]}" rollout status deployment/eval-b --timeout=600s

    apply_builders
    HYDRA_RECORD=$RECEIPTS HYDRA_UIDS="$DEPLOYMENT_UIDS" render_services '
      f.mkControlPlane {
        inherit image warmWorkers albVpcCidr;
        receiptA = r.receipt_a;
        receiptB = r.receipt_b;
        inherit (r) authorities sources;
        deploymentUids = json "HYDRA_UIDS";
        hostname = optional cfg.hostname;
        certificateArn = optional cfg.certificate_arn;
      }' | control_install apply

    for dep in scaler coordinator gateway; do
      "${KCTL[@]}" rollout status "deployment/$dep" --timeout=600s
    done

    if [[ -z $CLOUD && ( -n "$HOSTNAME" || -n "$CERT_ARN" || -n "$ZONE_ID" ) ]]; then
      DNS_INPUTS=$("$BASH" "$EKS_FILES/dns/observe.sh" "$CONTEXT" <<< "$SETTINGS")
      echo 'Private DNS unchanged. Review the separate alias plan per examples/eks-fleet/dns/README.md:'
      printf '%s\n' "$DNS_INPUTS"
    fi
    ;;

  status)
    "${KCTL[@]}" get deployments,pods -o wide
    if jq -e '.control_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
      "${KCTL[@]}" get hpa -o wide
    fi
    echo "=== Configured slots (including inactive claimants) ==="
    jq '. as $f | [.slots | to_entries[] | .key as $name | {name:$name, pool:$f.poolFor[$name],
      claimant:.value.claimant, warm:($f.baseline | index($name) != null)}]' <<< "$INVENTORY"
    echo "=== Worker Pod UIDs (for replan-lost) ==="
    "${KCTL[@]}" get pods -l hydra.io/autoscale=true -o 'custom-columns=NAME:.metadata.name,WORKER:.metadata.labels.hydra\.io/worker,CLAIMANT:.metadata.labels.hydra\.io/claimant,PHASE:.status.phase,NODE:.spec.nodeName,UID:.metadata.uid'
    gateway_ready
    ;;

  smoke)
    [[ -r "$SIGNING_KEY" ]] || { echo "Missing readable --signing-key" >&2; exit 1; }
    # Both forms submit real work. Verify the key and original installation
    # before either trigger, even if no cold recovery has been requested.
    PUB=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$SIGNING_KEY")
    RECOVERY_INPUTS=$(python3 "$SMOKE_CLIENT" submission-inputs "$STATE_DIR" "$PUB" <<< "$SETTINGS")
    verify_bootstrap "$STATE_DIR/fleet-receipts.json"
    HYDRA_RECEIPTS="$RECOVERY_INPUTS" nix_eval '
      let r = json "HYDRA_RECEIPTS";
      in if r.fingerprint == f.installationFingerprint {
        receiptA = r.a; receiptB = r.b; authorities = r.authorities or null;
      } then true
         else throw "Saved installation fingerprint mismatch"' >/dev/null
    fleet_list deployments -l hydra.io/autoscale=true | jq -e \
      --argjson f "$INVENTORY" --argjson saved "$RECOVERY_INPUTS" '
      $saved.a.managedWarmQueue as $q |
      ($saved.pins | keys) == ($f.slots | keys) and
      (.items | map(.metadata.name) | sort) == ($f.slots | keys) and
      all(.items[]; .metadata.name as $name |
        .metadata.deletionTimestamp == null and .metadata.uid == $saved.pins[$name] and
        .metadata.annotations["hydra.io/history"] == $q.wireHistory and
        .metadata.annotations["hydra.io/scope"] == $q.scope and
        .metadata.labels["hydra.io/claimant"] == $f.slots[$name].claimant and
        .spec.template.spec.nodeSelector["hydra.io/builder"] == $f.poolFor[$name] and
        .spec.replicas == (if $f.baseline | index($name) then 1 else 0 end) and
        (.status.readyReplicas // 0) == .spec.replicas)' >/dev/null || {
          echo 'Workers are not at the configured idle baseline or differ from saved identities.' >&2; exit 1; }
    kubectl --context "$CONTEXT" get nodes -l hydra.io/builder -o json | jq -e --argjson cfg "$SETTINGS" '
      [.items[].metadata.labels["hydra.io/builder"]] as $nodes |
      all($cfg.worker_capacity | to_entries[]; .key as $p |
        ([$nodes[] | select(. == $p)] | length) == ([.value.min_size, (.value.warm_workers // 0)] | max))' >/dev/null || {
          echo 'Builder nodes are not at the configured idle baseline.' >&2; exit 1; }
    gateway_ready >/dev/null

    # Do not submit fresh work through a mixed or legacy rollout.
    # As with the other preflights the operator owns the endpoint
    # binding and excludes concurrent changes to the deployment.
    fleet_list pods -l app.kubernetes.io/name=gateway | jq -e '
      all(.items[]; .metadata.annotations["hydra.io/registration"] == "registration-v2") and
      any(.items[]; .metadata.deletionTimestamp == null and
        any(.status.conditions[]?; .type == "Ready" and .status == "True"))' >/dev/null || {
          echo 'Expected ready registration-v2 gateways before submitting a burst.' >&2; exit 1; }
    runs=$(python3 "$SMOKE_CLIENT" burst "$BASE_URL")
    echo "$runs" | jq .
    mapfile -t OUTPUTS < <(jq -er '.[].path' <<< "$runs")
    [[ ${#OUTPUTS[@]} == 2 ]] || { echo "Expected outputs from both builds." >&2; exit 1; }
    # Native clouds verify through the mandatory cold issuer Pod with its
    # own reader identity. Never send provider keys to the client or worker.
    if [[ -z $CLOUD ]]; then
      nix --extra-experimental-features nix-command store verify \
        --recursive \
        --store "s3://$BUCKET?region=$REGION" \
        --option trusted-public-keys "$PUB" \
        --option narinfo-cache-positive-ttl 0 --option narinfo-cache-negative-ttl 0 \
        --sigs-needed 1 -- "${OUTPUTS[@]}"
    fi
    if [[ -n $IMAGE ]]; then
      jq -r '.[] | [.lane,.triggerId,.path] | @tsv' <<< "$runs" | while IFS=$'\t' read -r lane tid path; do
        recover_cache "$lane" "$tid" "$path" </dev/null
      done | jq -ces '
        # Validated published-HISTORY-REQUEST-GENERATION-ASSIGNMENT.
        # Never round a UInt64 through a JSON number or mistake a
        # different attempt on the same request for a second build.
        if length == 2 and (map(.reference | fromjson | .key | split("-")[2]) | unique | length) == 2
        then .[] else error("Expected recovery of two distinct managed requests") end'
    fi
    echo "Builds succeeded, cache signatures verified, and exact replay confirmed."
    ;;

  inspect-assignment|replan-unused|replan-quiesced|replan-lost)
    if [[ $CMD != inspect-assignment ]]; then check_claimants; fi
    POD=$(fleet_list pods -l app.kubernetes.io/name=coordinator | jq -r '
      [.items[] | select((.status.conditions // []) | any(.type == "Ready" and .status == "True")) | .metadata.name][0] // ""')
    [[ -n $POD ]] || { echo "No Ready coordinator Pod." >&2; exit 1; }
    if [[ $CMD == inspect-assignment ]]; then inspect_assignment inspect; exit 0; fi
    # Only the versioned entrypoints: never fall back to an old, unguarded
    # scheduler command. A quiesced UID is checked locally, not sent.
    args=("/bin/hydra-$CMD-v2" "/run/hydra/config/lane-$LANE-schedule.json" "$TID" "$CLAIMANT")
    if [[ $CMD == replan-lost ]]; then args+=("$UID_VAL"); fi
    if [[ -n $FALLBACK ]]; then args+=("$FALLBACK"); fi
    if [[ $CMD == replan-unused ]]; then
      echo 'Only an unclaimed launch is eligible. Use inspect-assignment for read-only observations.' >&2
      if [[ -n $FALLBACK ]]; then args+=(--require-replacement); fi
    fi
    run_retirement "${CMD#replan-}" "$UID_VAL"
    ;;

  recover-cache)
    receipts="$STATE_DIR/fleet-receipts.json"
    [[ -r $receipts ]] || { echo "Run install first so $receipts exists." >&2; exit 1; }
    if [[ -n $CLOUD ]]; then
      jq -e --arg key "$PUB" '.bindings.cacheKey == $key' "$receipts" >/dev/null || {
        echo 'Unrecognized signing key for this deployment.' >&2; exit 1; }
    fi
    RECOVERY_INPUTS=$(python3 "$SMOKE_CLIENT" recovery-inputs < "$receipts")
    recover_cache "$LANE" "$TID"
    ;;

  *) usage >&2 ;;
esac
