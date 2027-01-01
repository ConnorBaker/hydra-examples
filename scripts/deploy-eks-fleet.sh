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
  [recover-cache]='--image --lane --trigger-id --signing-public-key'
)
declare -Ar EKS_OPTIONAL=(
  [install]='--cache-image --stop-after-roster --staging-cache-url --staging-public-key --staging-netrc --staging-ca'
  [status]='--port --url'
  [smoke]='--image --cache-image --port --url'
  [recover-cache]='--cache-image'
)

usage() {
  local cmd option
  local -A values=(
    [--image]=DIGEST [--worker-image]=DIGEST [--cache-image]=DIGEST [--signing-key]=PATH [--lane]='{a|b}' [--trigger-id]=ID
    [--port]=18080 [--url]=HTTPS_URL [--signing-public-key]=KEY [--staging-cache-url]=URL
    [--staging-public-key]=KEY [--staging-netrc]=PATH [--staging-ca]=PATH
  )
  echo 'Usage: nix run .#deploy-eks-fleet -- --context CTX [--cloud azure|gcp] [--root DIR] [--state-dir DIR] COMMAND [ARGS...]'
  if [[ ${1:-2} != 0 ]]; then exit 2; fi
  for cmd in "${!EKS_REQUIRED[@]}"; do
    printf '  %s' "$cmd"
    for option in ${EKS_REQUIRED[$cmd]}; do printf ' %s %s' "$option" "${values[$option]}"; done
    for option in ${EKS_OPTIONAL[$cmd]-}; do printf ' [%s%s]' "$option" "${values[$option]:+ ${values[$option]}}"; done
    echo
  done
  echo 'Use --root for a separate OpenTofu directory; also supply --state-dir.'
  echo 'AKS/GKE: supply --cloud and --state-dir, use db-bootstrap and include --image for smoke.'
  echo 'Only AKS/GKE: install, smoke and recover-cache require the distinct --cache-image digest.'
  echo 'Use --port for local forwarding or --url for an HTTPS origin, not both.'
  echo 'External staging requires both --staging-cache-url and --staging-public-key.'
  exit 0
}

parse_eks() {
  local option allowed='--context --state-dir --cloud --root' value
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
      if [[ $option == --image || $option == --worker-image || $option == --cache-image ]]; then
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
  TF_ROOT=${seen[--root]-}
  [[ -z $TF_ROOT || -n ${seen[--state-dir]-} ]] || usage >&2
  export CACHE_IMAGE=${seen[--cache-image]-}
  IMAGE=${seen[--image]-} WORKER_IMAGE=${seen[--worker-image]-}
  if [[ $CMD == install && ${IMAGE##*@} == "${WORKER_IMAGE##*@}" ]]; then
    echo 'Control and worker images require distinct digests.' >&2; exit 1
  fi
  CLOUD=${seen[--cloud]-}
  if [[ -n $CLOUD ]]; then
    [[ $CLOUD =~ ^(azure|gcp)$ && -n ${seen[--state-dir]-} && $CMD != rds-bootstrap ]] || usage >&2
    [[ $CMD != smoke || -n $IMAGE ]] || usage >&2
    if [[ $CMD == install || $CMD == smoke || $CMD == recover-cache ]]; then
      [[ -n $CACHE_IMAGE ]] || usage >&2
      if [[ ${CACHE_IMAGE##*@} == "${IMAGE##*@}" || ${CACHE_IMAGE##*@} == "${WORKER_IMAGE##*@}" ]]; then
        echo 'The cache adapter requires a distinct digest.' >&2; exit 1
      fi
    fi
  elif [[ $CMD == db-bootstrap || -n $CACHE_IMAGE ]]; then usage >&2; fi
  SIGNING_KEY=${seen[--signing-key]-} PUB=${seen[--signing-public-key]-}
  STOP_AFTER_ROSTER=${seen[--stop-after-roster]-false}
  STAGING_URL=${seen[--staging-cache-url]-} STAGING_PUB=${seen[--staging-public-key]-}
  STAGING_NETRC=${seen[--staging-netrc]-} STAGING_CA=${seen[--staging-ca]-}
  PORT=${seen[--port]-18080} BASE_URL=${seen[--url]-}
  LANE=${seen[--lane]-} TID=${seen[--trigger-id]-}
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

render_workers() {
  nix_eval '
    let staging = json "HYDRA_STAGING";
    in f.mkBuilders {
      workerImage = getEnv "WORKER_IMAGE";
      nativeCache = cfg.cache; cacheImage = optional (getEnv "CACHE_IMAGE");
      receiptA = r.receipt_a;
      cacheBucket = cfg.cache_bucket;
      inherit (cfg) region;
      inherit warmWorkers;
      advertisedDerivationCaches.builder = if staging.url == "" then f.stagingUrl else staging.url;
      trustedPublicKeys = [ staging.key ];
      inputCacheSecret = staging.netrc;
      inputCacheCaSecret = staging.ca;
    }'
}

# A recovery Pod gets a database login. A repository match alone does not
# authorize another digest, even for a historical trigger.
release_images() {
  jq -ce --arg rev "$HYDRA_REVISION" --arg image "$IMAGE" --arg repo "$REPO" --arg cache "$CACHE_IMAGE" '
    .bindings.release | select((.cache // "")==$cache and .cache!=.worker and .cache!=.controller and .revision==$rev and (.controller==$image or $image=="") and
      .worker != .controller and all((.worker,.controller); startswith($repo+"@") and
        (ltrimstr($repo+"@") | test("^sha256:[a-f0-9]{64}\\z"))))' "$RECEIPTS" || {
      echo 'Missing or changed original Hydra revision or image pair.' >&2; exit 1; }
}

# Reuse the same render as installation, including the pinned sidecar and
# template defaults. Omitting --image still means no *recovery* after smoke.
verify_submission() {
  local pair
  pair=$(release_images)
  local IMAGE WORKER_IMAGE HYDRA_RECORD HYDRA_WARM HYDRA_STAGING ROSTER_START ROSTER_DONE
  IMAGE=$(jq -r .controller <<< "$pair")
  WORKER_IMAGE=$(jq -r .worker <<< "$pair")
  HYDRA_RECORD=$RECEIPTS
  HYDRA_WARM=$(jq -c .baseline <<< "$INVENTORY")
  HYDRA_STAGING=$(jq -ce .bindings.staging "$RECEIPTS")
  export IMAGE WORKER_IMAGE HYDRA_RECORD HYDRA_WARM HYDRA_STAGING
  # Do not feed a valid-looking partial List to verification on render failure.
  local workers evaluators controls foundation
  foundation=$(render_foundation)
  workers=$(render_workers)
  evaluators=$(render_evaluators)
  controls=$(render_controls "$EXPECTED_UIDS")
  printf '%s\n' "$foundation" "$workers" "$evaluators" "$controls" | jq -ces '
    select(length==4 and all(.[]; .kind=="List" and (.items|type=="array"))) |
    {kind:"List",items:map(.items)|add}' | control_install verify
  ROSTER_START=$STATE_DIR/fleet-roster.started
  ROSTER_DONE=$STATE_DIR/fleet-roster.complete
  roster_preflight deployed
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

die() { echo "$1" >&2; exit 1; }
setting() { jq -er "$1" <<< "$SETTINGS"; }
control_scaling() { jq -e '.control_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; }
public_key() { nix --extra-experimental-features nix-command key convert-secret-to-public < "$1"; }
separate_keys() {
  # Canonical 32-byte Nix public keys. A different name alone is not a
  # different key; a reused name with different bytes is ambiguous too.
  local key='^[A-Za-z0-9_.-]+:[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$'
  [[ $1 =~ $key && $2 =~ $key && ${1%%:*} != "${2%%:*}" && ${1#*:} != "${2#*:}" ]] ||
    die 'Expected distinct staging and artifact public keys.'
}

TF_DIR="examples/eks-fleet"
NS="hydra-fleet"
if [[ $# == 1 && ( $1 == --help || $1 == -h ) ]]; then usage 0; fi
parse_eks "$@"

output=eks_fleet
if [[ -n $CLOUD ]]; then TF_DIR="examples/$CLOUD/fleet"; output=deployment; fi
if [[ -n $TF_ROOT ]]; then
  if ! TF_DIR=$(realpath -e -- "$TF_ROOT") || [[ ! $TF_DIR -ef $TF_ROOT || ! -f $TF_DIR/main.tf ]]; then
    die 'Expected --root to name an OpenTofu directory with main.tf.'
  fi
else
  [[ -f "$TF_DIR/main.tf" ]] || die "Run from the repository root."
fi
SETTINGS=$(tofu -chdir="$TF_DIR" output -json "$output")
jq -es --arg cloud "$CLOUD" '
  length == 1 and (.[0] | ((has("workload") or has("site")) | not) and
    (.worker_capacity | type == "object" and length > 0) and
    (.writer | type == "string" and test("^[a-zA-Z0-9.-]+\\z")) and
    (if $cloud == "" then .rds_admin_secret_arn and .vpc_cidr and .provider == null and .cache == null
     else .provider == $cloud and .profile == "kubernetes" and .cache.provider == $cloud and
       .cache.region == .region and .cache.bucket == .cache_bucket and .builder_pools != null and
       has("control_cpu_targets") and has("listener_cpu_targets") and
       (.control_cpu_targets != null or .listener_cpu_targets == null) and
       (.service_groups | keys == ["service1","service2"]) and
       .zones == [.service_groups.service1,.service_groups.service2] and
       (.zones | (unique|length) == 2 and all(.[]; type == "string" and test("^[a-zA-Z0-9-]+\\z"))) and
       (.builder_pools | type == "object" and (map(.id)|unique|length) == length and
         (map(.max_nodes) | add) >= 2 and any(.[]; .capacity_type == "ON_DEMAND") and all(.[]; .capacity_type | IN("ON_DEMAND","SPOT")) and
         all(keys[]; (IN("system","service1","service2","default-pool")|not) and
           (if $cloud == "azure" then . != "aksmanagedap" and test("^[a-z][a-z0-9]{1,11}\\z")
            else test("^[a-z][a-z0-9-]{0,29}[a-z0-9]\\z") end))) and
       .worker_capacity == (.builder_pools | map_values(. + {min_size:.min_nodes,max_size:.max_nodes})) and
       .certificate_arn == null and .route53_zone_id == null and
       .rds_admin_secret_arn == null and (.endpoint | startswith("https://")) end))' <<< "$SETTINGS" >/dev/null ||
  die "Expected a matching grouped cluster from $TF_DIR."

CLUSTER=$(setting .cluster)
REGION=$(setting .region)
REPO=$(setting .repository)
# Syntax was checked before OpenTofu. Match the repository literally.
check_digest() {
  [[ -z $1 || ${1%@*} == "$REPO" ]] || die "$2 must be an immutable digest in $REPO"
}
check_digest "$IMAGE" --image
check_digest "$WORKER_IMAGE" --worker-image
check_digest "$CACHE_IMAGE" --cache-image
WRITER=$(setting .writer)
BUCKET=$(setting .cache_bucket)
ENDPOINT=$(setting .endpoint)
VPC_ID=$(setting '.vpc_id // ""')

HYDRA_CONTROL=$(jq -ce '{control_cpu_targets,listener_cpu_targets,service_groups,native:(.cache != null)}' <<< "$SETTINGS")
HYDRA_RENDER=$(jq -ce '
  if has("shared_evaluation") and (.shared_evaluation | type != "boolean") then error("Invalid shared_evaluation") end |
  {cache,builder_pools,shared_evaluation:(.shared_evaluation // false),zones,cache_bucket,region,
   hostname:(.hostname // ""),certificate_arn:(.certificate_arn // ""),vpc_cidr}' <<< "$SETTINGS")
export HYDRA_CONTROL HYDRA_RENDER
# Bind the ownership decision, not the tunable CPU percentages. Historical
# readback below deliberately requires no live scaling configuration.
SCALING=$(jq -c '
  if .control_cpu_targets == null and .cache == null then {} else
    {controlScaling:{groups:.service_groups,profile:(if .control_cpu_targets == null then "fixed-v1"
      elif .listener_cpu_targets == null then "cpu-v1" else "grow-listeners-v1" end)}} end +
  (if .cache == null then {} else {builderCapacity:(.builder_pools | map_values({id,capacity_type}))} end)' <<< "$SETTINGS")

STATE_DIR=$(realpath -m -- "$STATE_DIR")
RECEIPTS=$STATE_DIR/fleet-receipts.json
PENDING=$STATE_DIR/fleet-receipts.pending.json
TLS_CA=$STATE_DIR/ca.pem
KUBE=(kubectl --context "$CONTEXT")
KCTL=("${KUBE[@]}" -n "$NS")
source "$EKS_FILES/deploy.sh"
PROJECT=$(jq -er 'if . == null then "demo" else .project end' <<< "$HYDRA_WORKLOAD")
if [[ $CMD == install || $CMD == smoke || $CMD == recover-cache ]]; then
  for record in "$RECEIPTS" "$PENDING"; do
    # Historical reads need the original completed record, not live groups.
    if [[ $CMD == recover-cache && $record == "$PENDING" ]]; then continue; fi
    [[ -e $record || -L $record ]] || continue
    if [[ ! -f $record || -L $record ]] || ! check_workload "$record"; then
      die 'Missing or changed original workload binding or sources.'
    fi
    if [[ $CMD == recover-cache ]]; then continue; fi
    if [[ -n $CLOUD ]]; then
      jq -es --arg cache "$CACHE_IMAGE" 'length==1 and .[0].bindings.release.cache==$cache' "$record" >/dev/null ||
        die 'Missing or changed original cache adapter image.'
    fi
    jq -es --argjson scaling "$SCALING" '
      length == 1 and ((.[0].bindings | {controlScaling,builderCapacity}) == ($scaling | {controlScaling,builderCapacity}))' "$record" >/dev/null ||
      die 'Different service or builder profile. Restore the original settings.'
  done
fi
CONTEXT_SERVER=$("${KUBE[@]}" config view --minify -o jsonpath='{.clusters[0].cluster.server}') \
  || die "Cannot read Kubernetes context endpoint."
# AKS kubeconfig can spell the same private HTTPS origin with port 443.
# Neither side may introduce a path, credentials or a non-default port.
[[ $ENDPOINT =~ ^https://[a-zA-Z0-9.-]+(:443)?$ &&
   ( $CONTEXT_SERVER == "${ENDPOINT%:443}" || $CONTEXT_SERVER == "${ENDPOINT%:443}:443" ) ]] \
  || die "Kubernetes context does not match Terraform cluster endpoint."

# Check the native identity before any Secret, database or Pod write. An
# existing installation cannot move to another registry, cache or cluster.
if [[ -n $CLOUD ]]; then
  if [[ -n $CACHE_IMAGE ]]; then
    IMAGE="$CACHE_IMAGE" nix_eval 'f.cacheReader { inherit image; cache = cfg.cache; }' >/dev/null
  fi
  for record in "$RECEIPTS" "$PENDING"; do
    [[ -e $record || -L $record ]] || continue
    jq -es --argjson f "$SETTINGS" '
      length == 1 and (.[0].bindings as $b | $b.nativeCache == $f.cache and
        all(("cluster","endpoint","writer","repository","account"); $b[.] == $f[.]))' "$record" >/dev/null ||
      die 'Different cloud installation or object cache. Restore the original settings.'
  done
  if [[ $CMD == db-bootstrap || $CMD == install ]]; then
    if [[ ! -f $TLS_CA || -L $TLS_CA ]] || ! openssl x509 -in "$TLS_CA" -noout -checkend 0 >/dev/null; then
      die 'Provide the verified PostgreSQL CA bundle in the state directory.'
    fi
  fi
fi
mkdir -p "$STATE_DIR"

# Terraform addresses physical groups, Hydra addresses logical slots.
# Only the original two-worker output used one min_size per worker.
INVENTORY=$(nix_eval '{ inherit (f) poolFor slots baseline; }' | jq -ce --argjson cfg "$SETTINGS" '
  $cfg.worker_capacity as $capacity |
  if (.slots | length) < 2 then error("Deployment requires at least two logical workers") end |
  if ([.poolFor[]] | unique) != ($capacity | keys) then error("Builder pool mismatch") else . end |
  if $cfg.builder_pools == null then
    .baseline = [$capacity | to_entries[] | select(.value.min_size > 0) | .key]
  elif any($capacity | to_entries[]; .key as $k | .value as $v | $cfg.builder_pools[$k] as $p |
    [$p.min_nodes,$p.max_nodes,$p.warm_workers,$p.worker_slots,$p.capacity_type] !=
    [$v.min_size,$v.max_size,$v.warm_workers,$v.worker_slots,$v.capacity_type])
  then error("Inconsistent builder capacity") else . end')

ensure_ca() {
  if [[ ! -s "$TLS_CA" ]]; then
    [[ -z $CLOUD ]] || die 'Missing database CA.'
    curl -fsS https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem -o "$TLS_CA.new"
    mv "$TLS_CA.new" "$TLS_CA"
  fi
}

if [[ $CMD != rds-bootstrap && $CMD != db-bootstrap && $CMD != status ]]; then
  for record in "$STATE_DIR"/database.{started,complete}; do
    [[ -f $record && ! -L $record && -s $record ]] ||
      die 'Unconfirmed database bootstrap. Restore the original namespace receipts.'
  done
  DB_BINDING=$(<"$STATE_DIR/database.started")
  [[ $DB_BINDING == "$(<"$STATE_DIR/database.complete")" ]] || die 'Conflicting database bootstrap receipts.'
  check_namespace
fi

# Check the immutable reader before either new submission or recovery. A
# replacement Secret with the same name does not identify the original login.
if [[ $CMD == recover-cache || ( $CMD == smoke && -n $IMAGE ) ]]; then
  pin=$STATE_DIR/receiver.uid
  if [[ ! -f $pin || -L $pin || ! $(<"$pin") =~ ^[a-zA-Z0-9-]+$ ]] ||
      ! "${KCTL[@]}" get secret hydra-postgres-receiver -o json |
      jq -es --arg uid "$(<"$pin")" 'length == 1 and (.[0] |
        .metadata.uid == $uid and .metadata.deletionTimestamp == null and .immutable == true and
        .type == "Opaque" and (.data | keys) == ["ca.pem","pg_service.conf"])' >/dev/null; then
    die 'Missing or changed immutable recovery login. Check receiver.uid before dispatch.'
  fi
  # Do not dispatch a fresh burst if cold recovery is already blocked. The
  # create-only run still must succeed; the lookup is not a reservation.
  helper=$("${KCTL[@]}" get pod hydra-cache-recover --ignore-not-found -o name) ||
    die 'Cannot inspect recovery helper.'
  [[ -z $helper ]] || die 'Existing recovery helper. Reconcile before dispatch.'
fi

read_admin_password() {
  local admin=$STATE_DIR/admin-password
  [[ -f $admin && ! -L $admin && $(stat -c %a "$admin") == 600 && -O $admin ]] ||
    die 'Supply a private one-time hydra_admin password file.'
  ADMIN_PW=$(cat "$admin")
  [[ $ADMIN_PW =~ ^[a-f0-9]{64}$ && $(wc -c < "$admin") == 64 ]] ||
    die 'Expected exactly 64 lowercase hex characters.'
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
  reply=$(run_helper hydra-cache-recover "$IMAGE" hydra-cache-reader root stdin hydra-postgres-receiver recover-cache "$tid" <<< "$profile")
  python3 "$SMOKE_CLIENT" recover "$lane" "$history" "$@" <<< "$reply"
}

gateway_ready() {
  local route
  if [[ -z $BASE_URL ]]; then
    "${KCTL[@]}" port-forward service/gateway "$PORT:8080" >/dev/null 2>&1 &
    PF_PID=$!
    trap 'kill "$PF_PID" 2>/dev/null || true' EXIT
    BASE_URL="http://127.0.0.1:$PORT"
    for _ in $(seq 1 30); do
      kill -0 "$PF_PID" 2>/dev/null || die 'Gateway port-forward exited.'
      if curl -fsS "$BASE_URL/api/v1/ready" 2>/dev/null | jq -e '.ready == true' >/dev/null 2>&1; then break; fi
      sleep 2
    done
    kill -0 "$PF_PID" 2>/dev/null || return 1
  fi
  # The load balancer probe accepts any ready jobset. A burst needs both.
  for route in ready "jobsets/$PROJECT/a/ready" "jobsets/$PROJECT/b/ready"; do
    if [[ $CMD == status ]]; then echo "=== Gateway /api/v1/$route ==="; fi
    curl -fsS "$BASE_URL/api/v1/$route" | jq -se 'if length == 1 and .[0].ready == true then .[0] else false end' ||
      die "Gateway not ready: /api/v1/$route"
  done
}

case "$CMD" in
  rds-bootstrap|db-bootstrap)
    for record in "$STATE_DIR"/{database.started,database.complete,fleet-*,worker-deployments.json,staging-signing-key} \
        "$STATE_DIR"/{.fleet-record.*,.roster.*,.worker-deployments.*}; do
      [[ ! -e $record && ! -L $record ]] ||
        die 'Existing installation evidence; do not repeat database bootstrap.'
    done
    if [[ -n $CLOUD && $HYDRA_WORKLOAD == null ]]; then read_admin_password; fi
    for role in "${db_roles[@]}"; do
      file=$STATE_DIR/db-password-$role
      [[ -e $file || -L $file ]] || continue
      if [[ $HYDRA_WORKLOAD == null ]]; then prepare_db_passwords install; fi
      die 'Existing application credentials; do not repeat database bootstrap.'
    done
    create_namespace
    if [[ $HYDRA_WORKLOAD != null ]]; then
      check_sources
      if [[ -n $CLOUD ]]; then read_admin_password; fi
    elif [[ -n $CLOUD ]]; then
      check_portable_image
    fi
    prepare_db_passwords bootstrap
    ensure_ca
    if [[ -z $CLOUD ]]; then
      SECRET_ARN=$(setting .rds_admin_secret_arn)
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
    created=$(bootstrap_pod "$EKS_FILES/bootstrap-login.sh" "$db_pod" |
      "${KCTL[@]}" create -f - -o jsonpath='{.metadata.uid}') ||
      die 'Bootstrap Pod creation unconfirmed. Reconcile before proceeding.'
    [[ $created =~ ^[a-zA-Z0-9-]+$ ]] || die 'Missing bootstrap Pod UID.'
    pod_uid=$created
    check_namespace
    created=$(bootstrap_secret "$db_pod" "$pod_uid" |
      "${KCTL[@]}" create -f - -o jsonpath='{.metadata.uid}' 2>/dev/null) ||
      die 'Bootstrap Secret creation unconfirmed. Revoke access and reconcile.'
    [[ $created =~ ^[a-zA-Z0-9-]+$ ]] || die 'Missing bootstrap Secret UID.'
    secret_uid=$created
    "${KCTL[@]}" wait "pod/$db_pod" --timeout=330s --for=jsonpath='{.status.phase}'=Succeeded -o json |
      jq -es --arg uid "$pod_uid" 'length == 1 and (.[0] |
        .metadata.uid == $uid and .metadata.deletionTimestamp == null and
        .status.phase == "Succeeded" and (.status.containerStatuses | length == 1 and
          .[0].name == "bootstrap" and .[0].restartCount == 0 and .[0].state.terminated.exitCode == 0))' >/dev/null ||
      die 'Database bootstrap failed or unconfirmed. Revoke access, reconcile with DBA; do not retry.'
    trap - EXIT
    cleanup_rds
    check_namespace
    roster_publish "$STATE_DIR/database.complete" "$DB_BINDING"
    echo "Bootstrapped least-privilege roles (hydra_control, hydra_worker, hydra_eval_a, hydra_eval_b) and all 7 PostgreSQL databases."
    ;;

  install)
    # Older outputs could promise multiple logical workers but cap
    # their physical pool at one node. Keep inspection/recovery usable.
    jq -e '.builder_pools == null or ([.builder_pools[].max_nodes] | add) >= 2' <<< "$SETTINGS" >/dev/null ||
      die 'Installation requires capacity for at least two builder nodes.'
    if jq -e '.listener_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
      if [[ -z $STAGING_URL || -z $STAGING_PUB ]] || ! control_scaling; then
        die 'Listener growth requires elastic controls and external staging with a pinned key.'
      fi
      HYDRA_STAGING_URL="$STAGING_URL" HYDRA_STAGING_PUB="$STAGING_PUB" control_install check-staging
    fi
    if [[ -n $STAGING_URL ]]; then
      HYDRA_INPUT_URL="$STAGING_URL" nix_eval 'f.validCacheSelector (getEnv "HYDRA_INPUT_URL")' |
        jq -es 'length == 1 and .[0] == true' >/dev/null ||
          die 'Unsupported staging cache selector; check the URL before setup.'
    fi
    if control_scaling; then
      # Check the overlay and metrics API before bootstrap can create a
      # history. A node sample isn't proof that an HPA has Pod metrics;
      # also require ScalingActive from each HPA after rollout.
      render_services '{ items = []; }' >/dev/null
      "${KCTL[@]}" get --raw /apis/metrics.k8s.io/v1beta1/nodes | jq -es '
        length == 1 and (.[0] | .kind == "NodeMetricsList" and
        any(.items[]; .usage.cpu | type == "string" and length > 0))' >/dev/null ||
          die 'Expected a working resource metrics API before enabling control autoscaling.'
    fi
    if [[ $STOP_AFTER_ROSTER == true ]]; then
      require_unstarted_fleet
    fi
    # Custom jobs must match both exact image sources before credential access.
    if [[ $HYDRA_WORKLOAD != null ]]; then check_sources "$CLOUD"; fi
    [[ -r "$SIGNING_KEY" ]] || die "Missing readable --signing-key"
    prepare_db_passwords install
    if [[ $HYDRA_WORKLOAD == null ]]; then check_sources "$CLOUD"; fi
    ensure_ca

    HOSTNAME=$(setting '.hostname // ""')
    CERT_ARN=$(setting '.certificate_arn // ""')
    ZONE_ID=$(setting '.route53_zone_id // ""')

    CACHE_PUB=$(public_key "$SIGNING_KEY")
    if [[ -z $STAGING_URL ]]; then
      staging_key=$STATE_DIR/staging-signing-key
      if [[ ! -e $staging_key ]]; then
        existing=$("${KCTL[@]}" get secret hydra-staging-key --ignore-not-found -o name)
        [[ -z $existing && ! -e $RECEIPTS && ! -e $PENDING ]] ||
          die 'Restore the original staging signing key before reinstalling.'
        (set -o noclobber; nix --extra-experimental-features nix-command key generate-secret --key-name "$CLUSTER-staging-1" > "$staging_key")
      fi
      STAGING_PUB=$(public_key "$staging_key")
    fi
    separate_keys "$CACHE_PUB" "$STAGING_PUB"

    # rds-bootstrap owns namespace creation. Never update workloads,
    # install charts or publish permanent Secrets until admission passes.
    stage_credentials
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
      stage_secret hydra-staging-key "--from-file=signing-key=$staging_key"
    fi

    BINDINGS=$(jq -ce --argjson scaling "$SCALING" --arg revision "$HYDRA_REVISION" --arg controller "$IMAGE" --arg worker "$WORKER_IMAGE" --arg cache "$CACHE_IMAGE" \
      --arg cacheKey "$CACHE_PUB" --arg stagingKey "$STAGING_PUB" \
      --arg url "$STAGING_URL" --argjson netrc "$INPUT_SECRET" --argjson ca "$INPUT_CA_SECRET" '
      {cluster,endpoint,region,writer,cache_bucket,cacheKey:$cacheKey,release:({$revision,$controller,$worker} + (if $cache=="" then {} else {cache:$cache} end)),
       staging:{key:$stagingKey,url:$url,netrc:$netrc,ca:$ca}} +
      (if .cache != null then {nativeCache:.cache,account,repository} else {} end) +
      $scaling' <<< "$SETTINGS")
    prepare_install
    HYDRA_WARM=$(jq -c .baseline <<< "$INVENTORY")
    HYDRA_STAGING=$(jq -ce .staging <<< "$BINDINGS")
    export HYDRA_RECORD HYDRA_WARM HYDRA_STAGING IMAGE WORKER_IMAGE
    WORKERS_JSON=$(render_workers)
    install_rosters
    if [[ $STOP_AFTER_ROSTER == true ]]; then
      confirm_staged_fleet
      echo 'Rosters witnessed. No workloads started. Keep ingress fenced and independently verify the unused history.'
      exit 0
    fi

    install_foundation
    if [[ -z $CLOUD ]]; then install_addons; fi

    activate_fleet

    if [[ -z $CLOUD && ( -n "$HOSTNAME" || -n "$CERT_ARN" || -n "$ZONE_ID" ) ]]; then
      DNS_INPUTS=$("$BASH" "$EKS_FILES/dns/observe.sh" "$CONTEXT" ${TF_ROOT:+"$TF_DIR"} <<< "$SETTINGS")
      echo 'Private DNS unchanged. Review the separate alias plan per examples/eks-fleet/dns/README.md:'
      printf '%s\n' "$DNS_INPUTS"
    fi
    ;;

  status)
    "${KCTL[@]}" get deployments,pods -o wide
    if control_scaling; then
      "${KCTL[@]}" get hpa -o wide
    fi
    echo "=== Configured slots (including inactive claimants) ==="
    jq '. as $f | [.slots | to_entries[] | .key as $name | {name:$name, pool:$f.poolFor[$name],
      claimant:.value.claimant, warm:($f.baseline | index($name) != null)}]' <<< "$INVENTORY"
    echo "=== Worker Pod UIDs ==="
    "${KCTL[@]}" get pods -l hydra.io/autoscale=true -o 'custom-columns=NAME:.metadata.name,WORKER:.metadata.labels.hydra\.io/worker,CLAIMANT:.metadata.labels.hydra\.io/claimant,PHASE:.status.phase,NODE:.spec.nodeName,UID:.metadata.uid'
    gateway_ready
    ;;

  smoke)
    [[ -r "$SIGNING_KEY" ]] || die "Missing readable --signing-key"
    # Both forms submit real work. Verify the key and original installation
    # before either trigger, even if no cold recovery has been requested.
    PUB=$(public_key "$SIGNING_KEY")
    RECOVERY_INPUTS=$(python3 "$SMOKE_CLIENT" submission-inputs "$STATE_DIR" "$PUB" <<< "$SETTINGS")
    separate_keys "$PUB" "$(jq -er .bindings.staging.key "$RECEIPTS")"
    verify_bootstrap "$RECEIPTS"
    HYDRA_RECEIPTS="$RECOVERY_INPUTS" nix_eval '
      let r = json "HYDRA_RECEIPTS";
      in if r.fingerprint == f.installationFingerprint {
        receiptA = r.a; receiptB = r.b; authorities = r.authorities or null;
      } then true
         else throw "Saved installation fingerprint mismatch"' >/dev/null
    check_worker_set "$INVENTORY" || {
      echo 'Workers are not at the configured idle baseline or differ from saved identities.' >&2; exit 1; }
    fleet_list nodes -l hydra.io/builder | jq -e --argjson cfg "$SETTINGS" '
      [.items[].metadata.labels["hydra.io/builder"]] as $nodes |
      all(.items[]; .metadata.deletionTimestamp == null and .spec.unschedulable != true and
        (.metadata.labels["hydra.io/builder"] as $pool | $cfg.worker_capacity | has($pool)) and
        ([.status.conditions[] | select(.type=="Ready").status] == ["True"])) and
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
    verify_submission
    runs=$(python3 "$SMOKE_CLIENT" burst "$BASE_URL")
    echo "$runs" | jq .
    mapfile -t OUTPUTS < <(jq -er '.[].path' <<< "$runs")
    [[ ${#OUTPUTS[@]} == 2 ]] || die "Expected outputs from both builds."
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

  inspect-assignment)
    POD=$(fleet_list pods -l app.kubernetes.io/name=coordinator | jq -r '
      [.items[] | select((.status.conditions // []) | any(.type == "Ready" and .status == "True")) | .metadata.name][0] // ""')
    [[ -n $POD ]] || die "No Ready coordinator Pod."
    schedule=/run/hydra/config/lane-$LANE-schedule.json
    # Bound the whole read. Withhold even a valid snapshot if exec failed.
    snapshot=$("${KCTL[@]}" exec "$POD" -c scheduler -- /bin/timeout --kill-after=2s 30s \
      /bin/hydra-scheduler-postgres inspect-assignment-managed-warm-group "$schedule" "$TID" --single-selection |
      python3 -IB "$EKS_FILES/assignment.py" "$PROJECT" "$LANE" "$TID") ||
      die 'Cannot verify assignment.'
    printf '%s\n' "$snapshot"
    ;;

  recover-cache)
    [[ -f $RECEIPTS && ! -L $RECEIPTS ]] || die 'Restore the original fleet receipts.'
    RECOVERY_INPUTS=$(python3 "$SMOKE_CLIENT" recovery-inputs < "$RECEIPTS")
    release_images >/dev/null
    # Historical recovery needs only the original reader, not active workers
    # or a running Helm control plane. Derive its identity from the same site.
    expected=$(IMAGE="$IMAGE" nix_eval 'f.readerAnnotations cfg.cache')
    "${KCTL[@]}" get serviceaccount hydra-cache-reader -o json | fleet_object |
      jq -e --argjson expected "$expected" '
        .kind == "ServiceAccount" and .metadata.name == "hydra-cache-reader" and
        .metadata.namespace == "hydra-fleet" and .metadata.deletionTimestamp == null and
        ((.metadata.annotations // {}) | with_entries(select(.key | startswith("meta.helm.sh/") | not))) == $expected
      ' >/dev/null || die 'Missing or changed cache reader identity.'
    jq -e --arg key "$PUB" --argjson site "$SETTINGS" '
      .bindings as $b | $b.cacheKey == $key and $b.nativeCache == $site.cache and
      all(("cluster","endpoint","writer","region","cache_bucket"); $b[.] == $site[.])' "$RECEIPTS" >/dev/null ||
        die 'Different recovery site or signing key.'
    recover_cache "$LANE" "$TID"
    ;;

  *) usage >&2 ;;
esac
