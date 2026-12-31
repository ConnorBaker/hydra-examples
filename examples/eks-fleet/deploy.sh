# shellcheck shell=bash
# Shared by the grouped cluster operator and its air-gapped K3s drill.
# Run under errexit and pipefail; never call a deployment step as a condition.
source "$EKS_FILES/db-credentials.sh"
source "$EKS_FILES/helper.sh"
source "$EKS_FILES/installation.sh"

# Outside the packaged operator (e.g. a standalone worker check), never
# interpret an ordinary environment variable as installation policy.
if [[ ! -v HYDRA_WORKLOAD || ${HYDRA_WORKLOAD@a} != *r* ]]; then readonly HYDRA_WORKLOAD=null; fi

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

# Only service bundles get the scaling overlay, never workers.
render_services() {
  nix_eval "let overlay = import $EKS_FILES/control-scaling.nix {
    lib = import $NIX_LIB;
    settings = json \"HYDRA_CONTROL\";
  }; in overlay ($1)"
}
control_install() {
  python3 -IB "$EKS_FILES/control-install.py" "$1" "$EKS_FILES/control-capacity.json" "${KCTL[@]}"
}

delete_owned() {
  # A name is not proof of ownership. Check the UID on the DELETE itself.
  local options
  options=$(jq -cen --arg uid "$3" 'select($uid != "") |
    {apiVersion:"v1",kind:"DeleteOptions",preconditions:{uid:$uid}}') || return 1
  "${KCTL[@]}" delete --raw="/api/v1/namespaces/$NS/$1/$2" -f - <<< "$options" >/dev/null
}

# Namespace names and writer endpoints can be reused. Capture the UID from
# CREATE, never from a later GET. Exclude concurrent namespace administration:
# a GET cannot fence replacement after the check.
namespace_binding() {
  jq -ces --argjson workload "$HYDRA_WORKLOAD" --arg ns "$NS" --arg writer "$WRITER" --arg cluster "$CLUSTER" --arg endpoint "$ENDPOINT" '
    select(length == 1) | .[0] |
    select(.kind == "Namespace" and .metadata.name == $ns and .metadata.deletionTimestamp == null and
      .status.phase == "Active" and (.metadata.uid | type == "string" and test("^[a-zA-Z0-9-]+$"))) |
    {writer:$writer,cluster:$cluster,endpoint:$endpoint,namespace:$ns,uid:.metadata.uid} +
    (if $workload == null then {} else {$workload} end)'
}

check_namespace() {
  local live
  if ! live=$("${KUBE[@]}" get namespace "$NS" -o json | namespace_binding) ||
      [[ $live != "$DB_BINDING" ]]; then
    echo 'Missing, terminating or changed fleet namespace.' >&2; return 1
  fi
}

create_namespace() {
  # A new namespace excludes existing workloads (including dormant Pods
  # waiting for our Secret). Never apply over a restored namespace.
  DB_BINDING=$("${KUBE[@]}" create namespace "$NS" -o json | namespace_binding)
  roster_publish "$STATE_DIR/database.started" "$DB_BINDING"
  # The namespace controller creates the account asynchronously. Admission
  # requires it even for Pods which never mount an API token.
  "${KCTL[@]}" wait --for=create serviceaccount/default --timeout=60s >/dev/null || {
    echo 'Default ServiceAccount unavailable. Preserve the namespace and bootstrap intent.' >&2; exit 1; }
  check_namespace
}

check_portable_image() {
  run_helper hydra-fleet-portable "$IMAGE" '' nonroot nostdin '' sources-v2 cloud-store-v1 |
    fleet_object | jq -e '. == {cloud:"cloud-store-v1"}' >/dev/null || {
      echo 'Expected cloud-fleet-image with portable Nix and object cache support.' >&2; return 1; }
}

# Check both the credential-free image probe and the persisted sources
# against the package, not just against one another. Stock images retain
# their original rule: a single well-formed store directory for both lanes.
checked_sources() {
  jq -ce --argjson workload "$HYDRA_WORKLOAD" --argjson args "$EVALUATION_ARGS" '
    (.a.source | capture("^(?<dir>/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-hydra-fleet-jobs)/a\\.nix\\z").dir) as $dir |
    def job($lane): {source:($dir + "/" + $lane + ".nix"),evaluationArgs:$args};
    select(($workload == null or $workload.directory == $dir) and . == {a:job("a"),b:job("b")})'
}

check_sources() {
  if [[ -n ${1:-} || $HYDRA_WORKLOAD != null ]]; then check_portable_image || return 1; fi
  if ! SOURCES=$(run_helper hydra-fleet-sources "$IMAGE" '' nonroot nostdin '' sources-v2 |
    fleet_object | jq -ce 'select(. == {registration:"registration-v2",sources}) | .sources' | checked_sources); then
    echo 'Expected a registration-v2 control image before bootstrap.' >&2
    return 1
  fi
}

check_workload() {
  local sources
  sources=$(fleet_object < "$1" | jq -ce --argjson workload "$HYDRA_WORKLOAD" '
    select((has("site") or has("workload")) | not) |
    select(.bindings | type == "object" and (has("site") | not) and
      (if $workload == null then has("workload") | not else .workload == $workload end)) |
    if $workload == null then {} else select(.version == 2) | .sources end') || return 1
  if [[ $HYDRA_WORKLOAD != null ]]; then checked_sources <<< "$sources" >/dev/null; fi
}

stage_credentials() {
  local role name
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
    stage_secret "$name" "--from-file=pg_service.conf=$tmp/pg-$role.conf" "--from-file=ca.pem=$TLS_CA"
  done
  stage_secret hydra-cache-key "--from-file=signing-key=$SIGNING_KEY"
}

prepare_install() {
  local created
  if [[ $HYDRA_WORKLOAD != null ]]; then
    BINDINGS=$(jq -ce --argjson workload "$HYDRA_WORKLOAD" '. + {$workload}' <<< "$BINDINGS")
  fi
  bootstrap_preflight
  # Check the original worker bindings before granting temporary access,
  # then sample again inside prepare_fleet. Neither read is a lock.
  RECEIPTS=$STATE_DIR/fleet-receipts.json
  check_worker_set
  cat "$tmp/pg-control.conf" "$tmp/pg-eval-a.conf" "$tmp/pg-eval-b.conf" > "$tmp/pg-bootstrap.conf"
  check_namespace
  created=$("${KCTL[@]}" create secret generic hydra-postgres-bootstrap \
    "--from-file=pg_service.conf=$tmp/pg-bootstrap.conf" "--from-file=ca.pem=$TLS_CA" \
    -o jsonpath='{.metadata.uid}' 2>/dev/null) || {
    echo 'Unconfirmed bootstrap Secret. Reconcile before retrying.' >&2; exit 1; }
  [[ $created =~ ^[a-zA-Z0-9-]+$ ]] || { echo 'Missing bootstrap Secret UID.' >&2; exit 1; }
  bootstrap_uid=$created
  prepare_fleet
  delete_owned secrets hydra-postgres-bootstrap "$bootstrap_uid"
  bootstrap_uid=''
  HYDRA_RECORD=$RECEIPTS
  if [[ -e $PENDING ]]; then HYDRA_RECORD=$PENDING; fi
}

install_rosters() {
  local secret
  apply_builders preflight
  EVALUATORS_JSON=$(render_evaluators)
  control_install preflight <<< "$EVALUATORS_JSON"
  check_namespace
  for secret in "${pending_secrets[@]}"; do
    "${KCTL[@]}" create -f "$secret" >/dev/null
  done
  complete_fleet
}

render_foundation() {
  render_services 'f.mkFoundation {
    inherit image albVpcCidr; nativeCache = cfg.cache; includeBuiltInStaging = (json "HYDRA_STAGING").url == "";
  }'
}

install_foundation() {
  local foundation
  foundation=$(render_foundation)
  control_install apply <<< "$foundation"
}

render_evaluators() {
  render_services 'f.mkEvaluators { inherit image; inherit (r) authorities sources; inherit (cfg) zones; }'
}

render_controls() {
  HYDRA_RECORD=$RECEIPTS HYDRA_UIDS="$1" render_services '
    f.mkControlPlane {
      inherit image warmWorkers albVpcCidr;
      receiptA = r.receipt_a;
      receiptB = r.receipt_b;
      inherit (r) authorities sources;
      deploymentUids = json "HYDRA_UIDS";
      hostname = optional cfg.hostname;
      certificateArn = optional cfg.certificate_arn;
    }'
}

activate_fleet() {
  local controls
  control_install apply <<< "$EVALUATORS_JSON"
  apply_builders
  controls=$(render_controls "$DEPLOYMENT_UIDS")
  control_install apply <<< "$controls"
}
