# Exercise the actual packaged installer. Keep kubectl's client-side Secret
# encoder; fake the context, OpenTofu output and cluster responses only. The
# namespace already has workloads but the operator lost their receipt file.
set -euo pipefail
installer=$1

# Source the packaged functions without dispatching. Exercise both values
# layers and make sure a failed download or checksum never reaches Helm.
(
  # shellcheck source=scripts/deploy-eks-fleet.sh
  source "$installer"
  tmp='mock charts' CONTEXT='fixture context' CLUSTER='demo,x=y' REGION=us-east-2 VPC_ID='vpc-abc'
  HOSTNAME=example.invalid CERT_ARN=mock
  curl() { [[ $1 == -fsSL && $2 == https://*.tgz && $3 == -o && $4 == "$tmp/"*.tgz && $fail != curl ]]; }
  sha256sum() {
    local check
    IFS= read -r check || return 1
    [[ $* == '--check --status' && $check =~ ^[0-9a-f]{64}"  $tmp/".*\.tgz$ && $fail != digest ]]
  }
  helm() {
    local release=$7
    calls+=" $release"
    [[ $1 == --kube-context && $2 == "$CONTEXT" && ${*:3:4} == '-n kube-system upgrade --install' &&
       $8 == "$tmp/$release.tgz" && $9 == --values && ${*:11} == '--values - --wait --timeout=5m' ]] || return 1
    jq -e --arg release "$release" --slurpfile defaults "${10}" '
      if $release == "hydra-node-autoscaler" then
        $defaults == [{cloudProvider:"aws", rbac:{serviceAccount:{name:"hydra-node-autoscaler"}},
                       extraArgs:{"scale-down-unneeded-time":"2m"}}] and
        . == {awsRegion:"us-east-2",autoDiscovery:{clusterName:"demo,x=y",tags:[
          "k8s.io/cluster-autoscaler/enabled", "k8s.io/cluster-autoscaler/demo,x=y", "HydraBuilderGroup"]}}
      else
        $defaults == [{serviceAccount:{name:"aws-load-balancer-controller"}}] and
        . == {clusterName:"demo,x=y",region:"us-east-2",vpcId:"vpc-abc"}
      end' >/dev/null
  }
  calls=''
  for fail in curl digest; do
    if install_addons 2>/dev/null || [[ -n $calls ]]; then exit 1; fi
  done
  fail=''
  install_addons
  [[ $calls == ' hydra-node-autoscaler aws-load-balancer-controller' ]]
  calls=''
  CERT_ARN='' install_addons
  HOSTNAME='' install_addons
  [[ $calls == ' hydra-node-autoscaler hydra-node-autoscaler' ]]
)

mkdir -p examples/eks-fleet
touch examples/eks-fleet/main.tf
nix --extra-experimental-features nix-command key generate-secret --key-name fixture-1 > signing-key
# Role-distinct digest control inspired by Rio Build 59e832144 (Bernardo
# Meurer, Jörg Thalheim and the Rio Contributors); no Rio code is used.
image="example.invalid/hydra@sha256:$(printf '%064d' 0)"
worker_image="example.invalid/hydra@sha256:$(printf '%064d' 1)"

# Require the intended refusal, not just a nonzero exit due to bad fixtures.
refuse() {
  local reason=$1; shift
  if "$@" >out 2>err; then echo "Expected refusal: $reason ($*)" >&2; exit 1; fi
  grep -Eq -- "$reason" err || { cat err >&2; exit 1; }
}

# Follow the parsed CLI options through the actual packaged worker renderer.
# Check against expected roles in both orders, not merely that the digests differ.
(
  # shellcheck source=scripts/deploy-eks-fleet.sh
  source "$installer"
  # shellcheck source=examples/eks-fleet/deploy.sh
  source "$EKS_FILES/deploy.sh"
  jq '{receipt_a:.receiptA}' "$TEST_RECEIPTS" > worker-record
  export HYDRA_RECORD=$PWD/worker-record HYDRA_WARM='[]' HYDRA_STAGING='{"url":"","key":"fixture","netrc":null,"ca":null}'
  export HYDRA_RENDER='{"cache_bucket":"fixture","region":"us-east1","builder_pools":null,"shared_evaluation":false,"cache":{
    "provider":"gcp","bucket":"fixture","account":"example-project","region":"us-east1","tenant":"",
    "reader":"reader@example-project.iam.gserviceaccount.com","writer":"writer@example-project.iam.gserviceaccount.com"}}'
  check_images() {
    parse_eks --context fixture --cloud gcp --state-dir . install --image "$1" --worker-image "$2" --signing-key signing-key
    export IMAGE WORKER_IMAGE
    render_workers | jq -e --arg worker "$2" --arg control "$1" '
      [.items[] | select(.kind == "Deployment") | .spec.template.spec] |
      length == 2 and all(.[]; [.containers[] | select(.name=="worker").image]==[$worker] and
        [.initContainers[] | select(.name=="object-cache").image]==[$control])' >/dev/null
  }
  check_images "$image" "$worker_image"
  check_images "$worker_image" "$image"

  # Exercise the actual rendered template. Even a cold patch must pin the
  # observed version and preserve the scaler's original activation stamp.
  STATE_DIR=$PWD KCTL=(deployment) EXPECTED_UIDS='{"worker-a":"uid-a"}'
  WORKERS_JSON=$(render_workers | jq -ce '{items:[.items[]|select(.kind=="Deployment" and .metadata.name=="worker-a")]}')
  jq -e '.items[0] | .metadata += {generation:4,resourceVersion:"42",uid:"uid-a"} |
    .metadata.labels["hydra.io/scale-revision"]="active-3" | .metadata.labels["hydra.io/activation"]="active-3" |
    .spec.template.metadata.labels["hydra.io/activation"]="active-3" | .status.observedGeneration=4' <<<"$WORKERS_JSON" >current
  deployment() {
    case "$1 $2" in
      'get Deployment') jq "${change:-.}" current ;;
      'get pods') echo '{"items":[]}' ;;
      'get deployments') jq -s '{items:.}' current ;;
      'patch deployment')
        jq -e --argjson patch "$6" '$patch == [
          {op:"test",path:"/metadata/resourceVersion",value:"42"},
          {op:"replace",path:"/spec/template",value:.spec.template}]' current >/dev/null || return 1
        if [[ ${7-} == --dry-run=server ]]; then cat current; else echo write >>writes; fi ;;
      *) return 1 ;;
    esac
  }
  apply_builders preflight
  for generation in 4 5; do
    change="(.metadata.labels,.spec.template.metadata.labels)[\"hydra.io/activation\"]=\"active-$generation\"" \
      refuse 'Inconsistent Hydra activation labels' apply_builders preflight
  done
  change='.metadata.labels["app.kubernetes.io/managed-by"]="Helm"' refuse 'Unexpected ownership' apply_builders
  change='del(.metadata.generation)' refuse 'Missing worker generation' apply_builders
  drift='.spec.template.spec.containers[0].image="other"'
  change="$drift | .spec.replicas=1" refuse 'Drain worker-a' apply_builders
  [[ ! -e writes ]]
  change=$drift apply_builders
  [[ $(<writes) == write ]]
  rm worker-deployments.json
)

namespace() {
  jq -nc --arg uid "${NS_UID-fixture-uid}" --arg phase "${NS_PHASE-Active}" '
    {kind:"Namespace",metadata:{name:"hydra-fleet",uid:$uid},status:{phase:$phase}}'
  [[ ${NS_FAILED:-} != true ]]
}
export -f namespace
export EXPECTED_CONTROL=$image
driver=("$installer" --context fixture --state-dir)
op=("${driver[@]}" "$PWD")
install_args=(install --image "$image" --worker-image "$worker_image" --signing-key signing-key)
install=("${op[@]}" "${install_args[@]}")
cat >settings.json <<'JSON'
{"cluster":"fixture","endpoint":"https://example.invalid","vpc_id":"example",
 "vpc_cidr":"10.0.0.0/16","region":"us-east-2","repository":"example.invalid/hydra",
 "cache_bucket":"fixture","writer":"127.0.0.1","rds_admin_secret_arn":"fixture",
 "worker_capacity":{"worker-a":{"min_size":1,"capacity_type":"ON_DEMAND"},
                    "worker-b":{"min_size":0,"capacity_type":"SPOT"}}}
JSON
tofu() {
  if [[ -n ${dbcase:-} && $* == '-chdir=examples/azure/fleet output -json deployment' ]]; then jq "${SITE_FILTER:-.}" azure.json; return; fi
  [[ $* == '-chdir=examples/eks-fleet output -json eks_fleet' ]] || return 1
  if [[ -n ${DNS_SETTINGS:-} ]]; then printf '%s\n' "${CURRENT_FLEET:-$DNS_SETTINGS}"; return "${TOFU_EXIT:-0}"; fi
  jq --arg mode "${CONTROL_CASE:-fixed}" --arg routing "${BOOTSTRAP_CASE:-}" '
    (if $routing == "" then . else .shared_evaluation = ($routing == "shared") end) |
    if $mode == "fixed" then . else
      .control_cpu_targets = {gateway:65,highs:70,coordinator:75} |
      (if $mode == "grow" then .listener_cpu_targets = {"eval-a":55,"eval-b":70} else . end) |
      .service_groups = {"fixture-0":"az-a","fixture-1":"az-b"} end' settings.json
}

check_probe() {
  local overrides=$1; shift
  jq -e --args '.spec.initContainers == null and (.spec.volumes | all(has("secret") | not)) and
    .spec.containers[0].args == $ARGS.positional' -- "$@" <<< "${overrides#--overrides=}" >/dev/null
}
export -f check_probe

# Require the exact context, namespace and query in every operator phase.
kubectl() {
  if [[ -n ${CONTEXT_EXIT:-} && $* != '--context fixture get namespace hydra-fleet -o json' ]]; then
    echo "$*" >>context-requests
  fi
  [[ $1 == --context && $2 == fixture ]] || return 1
  shift 2
  case "$*" in
    'config view --minify -o jsonpath={.clusters[0].cluster.server}')
      echo "${CONTEXT_REPLY:-https://example.invalid}"
      return "${CONTEXT_EXIT:-0}" ;;
    'get namespace hydra-fleet -o json')
      if [[ ${dbcase:-} == changed || ( ${dbcase:-} == swapped && $(tail -1 actions) == Pod ) ]]; then
        NS_UID=changed namespace
      else
        namespace
      fi ;;
    'create namespace hydra-fleet -o json')
      [[ -n ${dbcase:-} ]] || { touch unexpected-operation; return 1; }
      echo namespace >>actions
      if [[ $dbcase == namespace ]]; then echo 'Namespace already exists' >&2; return 1; fi
      namespace ;;
    '-n hydra-fleet get secret hydra-postgres-receiver -o json')
      jq -nc --arg uid "${RECEIVER_UID:?}" '{metadata:{$uid},immutable:true,type:"Opaque",
        data:{"ca.pem":"YQ==","pg_service.conf":"YQ=="}}' ;;
    *)
      [[ $1 == -n && $2 == hydra-fleet ]] || return 1
      namespaced "${@:3}" ;;
  esac
}

namespaced() {
  case "$*" in
    'get --raw /apis/metrics.k8s.io/v1beta1/nodes')
      if [[ $CONTROL_CASE == empty ]]; then echo '{"kind":"NodeMetricsList","items":[]}'; return; fi
      echo '{"kind":"NodeMetricsList","items":[{"usage":{"cpu":"500m"}}]}'
      [[ $CONTROL_CASE == ready || $CONTROL_CASE == grow ]] ;;
    'get secret '*|'delete pod hydra-fleet-sources '*|'delete pod hydra-fleet-capability '*) ;;
    'create secret generic '*' --dry-run=client -o json') command kubectl "$@" ;;
    'create secret generic hydra-postgres-bootstrap '*)
      # Reuse the real generated inputs to check all seven rendered services.
      cp "${5#--from-file=pg_service.conf=}" operator.conf || return 1
      echo bootstrap-uid ;;
    'run hydra-fleet-sources '*) check_probe "$5" sources-v2 ;;
    'logs hydra-fleet-sources') printf '%s\n' "$SOURCE_REPLY"; return "${SOURCE_EXIT:-0}" ;;
    'get pods -o json') echo "$PODS" ;;
    'run hydra-fleet-capability '*) check_probe "$5" sources-v2 bootstrap-staged-v1 ;;
    'logs hydra-fleet-capability') echo "$CAPABILITY"; return "${CAPABILITY_EXIT:-0}" ;;
    'get configmaps -o json'|'get replicasets,pods -l hydra.io/autoscale=true -o json') echo '{"items":[]}' ;;
    'get deployments -o json')
      if [[ ${PAGED:-} == yes ]]; then echo '{"metadata":{"continue":"more"},"items":[]}'
      elif [[ -n ${BOOTSTRAP_CASE:-} ]]; then echo '{"items":[]}'; else echo '{"items":[{}]}'; fi ;;
    'delete pod hydra-fleet-fresh '*|'logs hydra-fleet-fresh') ;;
    'run hydra-fleet-fresh '*)
      jq -e '.spec.containers[0].args == ["observe-fleet","fresh"]' <<< "${5#--overrides=}" >/dev/null ;;
    'run hydra-fleet-bootstrap-a -i --quiet --restart=Never '*)
      [[ $6 == "--image=$EXPECTED_CONTROL" ]] || return 1
      jq -cer '.spec.containers[0].args' <<< "${7#--overrides=}" > bootstrap-command || return 1
      cat > bootstrap-request
      echo 'Fixture stopped at journal provisioning' >&2
      return 73 ;;
    'delete --raw=/api/v1/namespaces/hydra-fleet/secrets/hydra-postgres-bootstrap -f -')
      jq -e '.kind == "DeleteOptions" and .preconditions.uid == "bootstrap-uid"' >/dev/null && touch cleanup-confirmed ;;
    *) echo "Unmocked action: $1 $2 $3" >>unexpected-operation; return 1 ;;
  esac
}
# subprocesses cannot inherit the kubectl shell fixture. The real Python
# release tests check both Helm and the independent API listing.
python3() {
  if [[ ${2:-} == */control-install.py && ${3:-} == unstarted ]]; then
    if [[ ${PRIOR_RELEASE:-} == true ]]; then echo 'Prior release' >&2; return 1; fi
    return 0
  fi
  command python3 "$@"
}
export -f tofu kubectl namespaced python3

# Matching stdout cannot authorize a failed context read. Stop before even
# creating the operator directory, just as for a different endpoint.
context_status=("${driver[@]}" "$PWD/failed-context" status --url https://example.invalid)
CONTEXT_EXIT=71 refuse 'Cannot read Kubernetes context endpoint' "${context_status[@]}"
[[ $(<context-requests) == '--context fixture config view --minify -o jsonpath={.clusters[0].cluster.server}' ]]
[[ ! -s out && ! -e failed-context ]]
for server in https://other.invalid https://other.invalid:443 http://example.invalid:443 \
    https://example.invalid:8443 https://example.invalid:443:443 https://example.invalid:443/ \
    https://example.invalid:443/path https://example.invalid?x https://example.invalid#x \
    https://user@example.invalid:443 https://example.invalid:443@other.invalid; do
  CONTEXT_REPLY=$server refuse 'Kubernetes context does not match' "${context_status[@]}"
  [[ ! -s out && ! -e failed-context && ! -e unexpected-operation ]]
done

# Drive the real client-side manifests. No --rm or delete-by-name on an
# uncertain create, no installation after an unconfirmed owner bootstrap.
(
  export dbcase
  # The native path uses the same guard with the AKS-style explicit port,
  # a pre-supplied CA and the one-time DBA login instead of Secrets Manager.
  jq '
    del(.rds_admin_secret_arn) | .provider="azure" | .profile="kubernetes" |
    .cache={provider,region,bucket:.cache_bucket,account:"fixture",
      tenant:"00000000-0000-0000-0000-000000000001",reader:"00000000-0000-0000-0000-000000000002",
      writer:"00000000-0000-0000-0000-000000000003"} |
    .builder_pools={steady:{id:1,min_nodes:0,max_nodes:2,warm_workers:0,worker_slots:2,capacity_type:"ON_DEMAND"}} |
    .builder_pools.burst=(.builder_pools.steady + {id:2}) | .service_groups={service1:"az-a",service2:"az-b"} |
    .worker_capacity=(.builder_pools | map_values(. + {min_size:.min_nodes,max_size:.max_nodes})) |
    .zones=["az-a","az-b"] | .control_cpu_targets=null | .listener_cpu_targets=null' settings.json >azure.json
  mkdir -p examples/azure/fleet
  touch examples/azure/fleet/main.tf
  export CONTEXT_REPLY=https://example.invalid:443 RECEIVER_UID=replacement
  dbcase=azure
  rm -f context-requests
  for bad in 'del(.control_cpu_targets)' 'del(.listener_cpu_targets)' 'del(.zones)' '.zones|=reverse' \
      '(.zones[0],.service_groups.service1)=""' '(.zones[0],.service_groups.service1)="az-b"' \
      '.builder_pools.steady.id=2|.builder_pools.burst.id=1' '.builder_pools.extra=.builder_pools.steady' \
      '.worker_capacity.burst.id=3' '.listener_cpu_targets={"eval-a":60,"eval-b":65}'; do
    SITE_FILTER=$bad CONTEXT_EXIT=70 refuse 'Expected a matching grouped cluster' \
      "${driver[@]}" "$PWD/rejected-site" --cloud azure db-bootstrap --image "$image"
    [[ ! -e context-requests && ! -e rejected-site ]]
  done
  mkdir accepted-site
  jq '{bindings:{controlScaling:{profile:"fixed-v1",groups:.service_groups},
                 builderCapacity:{steady:"ON_DEMAND",burst:"ON_DEMAND"}}}' azure.json >accepted-site/fleet-receipts.json
  native=("${driver[@]}" "$PWD/accepted-site" --cloud azure)
  for option in install smoke; do
    if [[ $option == install ]]; then args=("${install_args[@]}"); else args=(smoke --image "$image" --signing-key signing-key); fi
    SITE_FILTER='(.builder_pools.burst.capacity_type,.worker_capacity.burst.capacity_type)="SPOT"' \
      CONTEXT_EXIT=70 refuse 'Different service or builder profile' "${native[@]}" "${args[@]}"
    [[ ! -e context-requests ]]
  done
  CONTEXT_EXIT=70 refuse 'Cannot read Kubernetes context' "${native[@]}" "${install_args[@]}"
  rm context-requests
  namespaced() {
    case "$*" in
      'wait --for=create serviceaccount/default --timeout=60s')
        echo account >>actions
        [[ $dbcase != timeout ]] ;;
      'delete pod hydra-fleet-portable --ignore-not-found') ;;
      'run hydra-fleet-portable '*) check_probe "$5" sources-v2 cloud-store-v1 ;;
      'logs hydra-fleet-portable')
        echo capability >>actions
        if [[ $dbcase == wrong-image ]]; then echo '{"registration":"registration-v2"}'
        else echo '{"cloud":"cloud-store-v1"}'; fi ;;
      'create secret generic hydra-rds-bootstrap-tmp '*' --dry-run=client -o json') command kubectl "$@" ;;
      'create -f - -o jsonpath={.metadata.uid}')
        local manifest kind
        manifest=$(cat) || return 1
        kind=$(jq -er .kind <<< "$manifest") || return 1
        echo "$kind" >>actions
        if [[ $kind == Pod ]]; then
          jq -e '.metadata.name == "hydra-rds-bootstrap" and .spec.restartPolicy == "Never" and
            .spec.containers[0].stdin != true and .spec.activeDeadlineSeconds == 300 and
            .spec.volumes[0].secret.secretName == "hydra-rds-bootstrap-tmp"' <<< "$manifest" >/dev/null || return 1
          echo pod-uid
          [[ $dbcase != pod ]]
        else
          jq -ej 'select(.kind == "Secret" and .immutable and .metadata.name == "hydra-rds-bootstrap-tmp" and
            .metadata.ownerReferences == [{apiVersion:"v1",kind:"Pod",name:"hydra-rds-bootstrap",uid:"pod-uid"}]) |
            .data["bootstrap.sql"] | @base64d' <<< "$manifest" > guarded.sql || return 1
          echo secret-uid
          [[ $dbcase != secret ]]
        fi ;;
      'wait pod/hydra-rds-bootstrap --timeout=330s --for=jsonpath={.status.phase}=Succeeded -o json')
        echo wait >>actions
        jq -n --arg fault "$dbcase" '{metadata:{uid:(if $fault == "replacement" then "other" else "pod-uid" end)},
          status:{phase:"Succeeded",containerStatuses:[{name:"bootstrap",restartCount:0,
          state:{terminated:{exitCode:(if $fault == "failed" then 1 else 0 end)}}}]}}'
        [[ $dbcase != lost ]] ;;
      'delete --raw=/api/v1/namespaces/hydra-fleet/'*' -f -')
        local uid
        case $2 in
          */pods/hydra-rds-bootstrap) uid="pod-uid" ;;
          */secrets/hydra-rds-bootstrap-tmp) uid="secret-uid" ;;
          *) echo unexpected >>actions; return 1 ;;
        esac
        jq -e --arg uid "$uid" '.kind == "DeleteOptions" and .preconditions.uid == $uid' >/dev/null || return 1
        echo "$uid" >>actions
        [[ $dbcase != cleanup || $uid != secret-uid ]] ;;
      *) echo unexpected >>actions; return 1 ;;
    esac
  }
  aws() { [[ $dbcase != azure ]] && echo '{"password":"mock-admin-only"}'; }
  export -f namespaced aws
  # The trace is an independent expectation, including cleanup order and
  # the exact point at which each failed acknowledgement must stop writes.
  while IFS='|' read -r dbcase expected reason <&3; do
    state="$PWD/db-$dbcase"
    mkdir "$state"
    cp ca.pem "$state/ca.pem"
    : >actions
    dbop=("${driver[@]}" "$state")
    bootstrap=("${dbop[@]}" rds-bootstrap --image "$image")
    if [[ $dbcase == azure || $dbcase == wrong-image ]]; then
      dbop+=(--cloud azure)
      bootstrap=("${dbop[@]}" db-bootstrap --image "$image")
      rm "$state/ca.pem"
      refuse 'Provide the verified PostgreSQL CA' "${bootstrap[@]}"
      cp ca.pem "$state/ca.pem"
      refuse 'Supply a private one-time' "${bootstrap[@]}"
      printf '%064d\n' 0 > "$state/admin-password"
      chmod 600 "$state/admin-password"
      refuse 'Expected exactly 64' "${bootstrap[@]}"
      printf '%064d' 0 > "$state/admin-password"
      [[ ! -s actions ]]
    fi
    if [[ -z $reason ]]; then
      "${bootstrap[@]}" >out 2>err || { cat err >&2; exit 1; }
      cmp "$state/database.started" "$state/database.complete"
      for bad in NS_UID=other NS_UID= NS_PHASE=Terminating NS_FAILED=true; do
        refuse 'changed fleet namespace' env "$bad" "${dbop[@]}" "${install_args[@]}"
      done
      if [[ $dbcase == azure ]]; then
        refuse 'Missing or changed immutable recovery' "${dbop[@]}" smoke --image "$image" --signing-key signing-key
        echo original > "$state/receiver.uid"
        refuse 'Missing or changed immutable recovery' "${dbop[@]}" recover-cache --image "$image" --lane a --trigger-id first --signing-public-key fixture-public
      fi
    else
      refuse "$reason" "${bootstrap[@]}"
      [[ ! -e $state/database.complete ]]
      if [[ $dbcase != namespace ]]; then
        refuse 'Unconfirmed database bootstrap' "${dbop[@]}" "${install_args[@]}"
      fi
    fi
    if [[ $dbcase != namespace ]]; then refuse 'Existing installation evidence' "${bootstrap[@]}"; fi
    [[ $(paste -sd' ' actions) == "$expected" ]]
  done 3<<'CASES'
namespace|namespace|Namespace already exists
timeout|namespace account|Default ServiceAccount unavailable
changed|namespace account|changed fleet namespace
swapped|namespace account Pod pod-uid|changed fleet namespace
pod|namespace account Pod|Bootstrap Pod creation unconfirmed
secret|namespace account Pod Secret pod-uid|Bootstrap Secret creation unconfirmed
replacement|namespace account Pod Secret wait secret-uid pod-uid|Database bootstrap failed or unconfirmed
failed|namespace account Pod Secret wait secret-uid pod-uid|Database bootstrap failed or unconfirmed
lost|namespace account Pod Secret wait secret-uid pod-uid|Database bootstrap failed or unconfirmed
cleanup|namespace account Pod Secret wait secret-uid pod-uid|Unconfirmed bootstrap cleanup
success|namespace account Pod Secret wait secret-uid pod-uid|
wrong-image|namespace account capability|Expected cloud-fleet-image
azure|namespace account capability Pod Secret wait secret-uid pod-uid|
CASES
  # Same SQL exercised over TLS by credential_pod.py, not the raw shared input.
  cmp "$BOOTSTRAP_SQL" guarded.sql
)

# The AWS installation below uses the identity witnessed during bootstrap.
cp db-success/database.{started,complete} .
# A partial credential set must stop before a CA download or source Pod mutation.
(
  mkdir incomplete
  cp db-password-control incomplete/
  curl() { touch unexpected-operation; return 1; }
  export -f curl
  reject_partial() {
    : >context-requests
    CONTEXT_EXIT=0 refuse 'db-password-worker' "${driver[@]}" incomplete "$@"
    [[ ! -e unexpected-operation && ! -e incomplete/ca.pem && $(wc -l <context-requests) == 1 ]]
  }
  reject_partial rds-bootstrap --image "$image"
  cp database.{started,complete} incomplete/
  reject_partial "${install_args[@]}"
)

# An if condition suppresses errexit. An invalid override must still stop
# before either deleting a prior Pod or trying to run its replacement.
# shellcheck source=examples/eks-fleet/helper.sh
source "$HELPER_SCRIPT"
KCTL=(kubectl --context fixture -n hydra-fleet)
if PG_PRIVATE=invalid run_helper hydra-cache-recover "$image" hydra-cache-reader root stdin \
    hydra-postgres-receiver recover-cache first 2>operator.log; then exit 1; fi
[[ ! -e unexpected-operation ]]

# Exercise the packaged overlay import, including a good sample followed by
# a failed command. No bootstrap writes or accidental legacy adoption.
refuse_install() {
  local reason=$1; shift
  refuse "$reason" "${install[@]}" "$@"
  [[ ! -e operator.conf && ! -e cleanup-confirmed && ! -e unexpected-operation &&
     ! -e fleet-receipts.json && ! -e fleet-receipts.pending.json ]]
}
# Use independently specified source paths and evaluator arguments.
export SOURCE_REPLY PODS='{"items":[]}' CAPABILITY='{"bootstrap":"staged-v1"}'
SOURCE_REPLY=$(jq -nc --arg dir /nix/store/00000000000000000000000000000000-hydra-fleet-jobs '
  def job($lane): {source:($dir + "/" + $lane + ".nix"),
    evaluationArgs:["--impure","--workers","1","--force-recurse","--eval-store","daemon","--max-memory-size","0"]};
  {registration:"registration-v2",sources:{a:job("a"),b:job("b")}}')
old_sources=$(jq .sources <<< "$SOURCE_REPLY")
source_error='Expected a registration-v2 control image before bootstrap'
CONTROL_CASE=grow refuse_install 'Listener growth requires elastic controls and external staging'
pub=$(nix --extra-experimental-features nix-command key convert-secret-to-public < signing-key)
for url in https://cache.example.org./nix https://cache.example.org/nix//cache; do
  for profile in fixed grow; do
    CONTROL_CASE=$profile refuse_install 'Unsupported staging cache selector' \
      --staging-public-key "$pub" --staging-cache-url "$url"
  done
done
for host in staging-cache staging-cache.hydra-fleet staging-cache.hydra-fleet.svc \
            STAGING-CACHE.hydra-fleet.svc.cluster.local. staging-cache.hydra-fleet.svc.private; do
  CONTROL_CASE=grow refuse_install 'Listener growth requires an independent HTTPS staging endpoint' \
    --staging-public-key "$pub" --staging-cache-url "https://$host:8081"
done
CONTROL_CASE=grow SOURCE_REPLY=$old_sources refuse_install "$source_error" \
  --staging-public-key "$pub" --staging-cache-url 'https://cache.example.invalid:443/nix'
for control in empty failed; do
  CONTROL_CASE=$control SOURCE_REPLY=$old_sources refuse_install 'Expected a working resource metrics API'
done
CONTROL_CASE=ready SOURCE_REPLY=$old_sources refuse_install "$source_error"
CONTROL_CASE=ready refuse_install 'cannot adopt legacy workloads' --adopt-legacy
SOURCE_REPLY=$old_sources refuse_install "$source_error"
for change in '.registration="registration-v1"' '., {}' '.sources={a:{},b:{}}' '.sources.b=.sources.a' \
    '.sources.b.source |= sub("0000";"1000")' '.sources.b.evaluationArgs[2]="2"' '.sources.a.extra=null'; do
  probe=$(jq -c "$change" <<< "$SOURCE_REPLY")
  SOURCE_REPLY=$probe refuse_install "$source_error"
done
SOURCE_EXIT=1 refuse_install "$source_error"
SOURCE_REPLY="{\"registration\":\"registration-v1\",${SOURCE_REPLY#\{}" refuse_install "$source_error"
echo 'Refused ten unconfirmed or malformed image responses before creating a bootstrap Secret'
refuse_install 'Roster-only staging requires an empty deployment namespace' --stop-after-roster
capability_error='Fresh installation requires a staged-v1 control image'
for reply in "$SOURCE_REPLY" $'{}\n'"$CAPABILITY" '{"bootstrap":"unsupported","bootstrap":"staged-v1"}'; do
  CAPABILITY=$reply refuse_install "$capability_error"
done
CAPABILITY_EXIT=19 refuse_install "$capability_error"
PODS='{"items":[{"metadata":{"name":"hydra-fleet-bootstrap"}}]}' refuse_install 'Outstanding fleet writer'
PODS='{"metadata":{"continue":"more"},"items":[]}' refuse_install 'Incomplete Pod listing'
PODS='{"items":[{"metadata":{"name":"hydra-fleet-bootstrap-a"}}]}' refuse_install 'Unconfirmed bootstrap writer'
PAGED=yes refuse_install 'Incomplete deployment listing'
refuse_install 'restore the original installation record'

# Exercise the packaged Terraform -> renderer -> create-only helper boundary.
# Independent simulated namespaces: discard only the synthetic intents here.
PRIOR_RELEASE=true BOOTSTRAP_CASE=paired refuse_install 'Prior release'
PRIOR_RELEASE=true BOOTSTRAP_CASE=paired refuse_install 'Prior release' --stop-after-roster
for routing in paired shared; do
  rm -f bootstrap-command bootstrap-request cleanup-confirmed fleet-bootstrap-a.started
  BOOTSTRAP_CASE=$routing refuse 'Fixture stopped at journal provisioning' "${install[@]}"
  [[ -e cleanup-confirmed && ! -e unexpected-operation && ! -e fleet-receipts.pending.json ]]
  cat pg-{control,eval-a,eval-b}.conf | sed "s|$PGSSLROOTCERT|/run/hydra/postgres/ca.pem|g" | cmp - operator.conf
  [[ -s fleet-bootstrap-a.started && ! -e fleet-bootstrap-b.started ]]
  jq -e --arg routing "$routing" --arg hash "$(sha256sum <bootstrap-request | cut -d ' ' -f1)" --slurpfile cmd bootstrap-command '
    $cmd == [["bootstrap-fleet-a-v1", $hash]] and
    .setup_a.host == "eval-a.hydra-fleet.svc.cluster.local" and
    [.setup_a.rule.authority, .setup_b.rule.authority] == [null, null] and
    [.eval_a.postgresJournal.service, .eval_b.postgresJournal.service] == ["journal_a", "journal_b"] and
    if $routing == "shared" then
      .evaluationRouting == "shared-v1" and .setup_b.host == .setup_a.host
    else
      (has("evaluationRouting") | not) and .setup_b.host == "eval-b.hydra-fleet.svc.cluster.local"
    end' bootstrap-request >/dev/null
done

STATE_DIR=$PWD

# Now drive the packaged commands with three slots on two pools. In one
# pool a node stays up without a Pod. In the other the warm Pod drives the
# autoscaler above min_size. Do not let the fixture contact a real cluster.
jq '
  .zones = ["us-east-2a", "us-east-2b"] | .builder_pools = {
    steady:{id:7,capacity_type:"ON_DEMAND",worker_slots:2,min_nodes:1,max_nodes:2,warm_workers:0},
    burst:{id:3,capacity_type:"SPOT",worker_slots:1,min_nodes:0,max_nodes:1,warm_workers:1}} |
  .worker_capacity = (.builder_pools | map_values({capacity_type,worker_slots,warm_workers,min_size:.min_nodes,max_size:.max_nodes}))' settings.json >multi.json
export RECEIVER_UID=reader
namespaced() {
  if [[ $1 == exec ]]; then echo exec >>dispatches; fi
  case "$*" in
    'get serviceaccount hydra-cache-reader -o json')
      jq -nc '{kind:"ServiceAccount", metadata:{name:"hydra-cache-reader",namespace:"hydra-fleet"}}'"${ACCOUNT_FILTER:-}" ;;
    'get nodes -l hydra.io/builder -o json')
      jq -n '{items:[("steady", "burst") | {metadata:{labels:{"hydra.io/builder":.}},
        status:{conditions:[{type:"Ready",status:"True"}]}}]}'"${NODE_FILTER:-}" ;;
    'get deployments -o json') cat deployments.json ;;
    'get configmap scaler-'*' -o json') jq -e --arg name "$3" '.items[]|select(.metadata.name==$name)' controls ;;
    'get pods -o json') echo "$PODS" ;;
    'exec deployment/coordinator -c scheduler -- /bin/hydra-fleet observe-fleet roster')
      jq -c "${SCOPE_FILTER:-.}" scopes
      return "${SCOPE_EXIT:-0}" ;;
    'get deployments,pods -o wide'|'get pods -l hydra.io/autoscale=true '*) ;;
    'delete pod hydra-cache-recover --ignore-not-found') ;;
    'run hydra-cache-recover --rm -i --quiet '*)
      local tid="${FIRST_TRIGGER:-first}" lane
      lane=$(jq -er --arg first "$tid" 'select(.spec.serviceAccountName == "hydra-cache-reader" and
        (.spec.containers[0] | .stdin == true and .stdinOnce == true) and
        ([.spec.volumes[].secret.secretName? | select(.!=null)] == ["hydra-postgres-receiver"])) |
        .spec.containers[0].args |
        if . == ["recover-cache", $first] then "a"
        elif . == ["recover-cache", "second"] then "b"
        else error("Unexpected recovery arguments") end' <<< "${8#--overrides=}") || return 1
      if [[ $lane == b ]]; then tid=second; fi
      jq -e --arg lane "$lane" '.jobset == $lane and .project == "demo" and .directory == "/tmp/recovery" and
        .managedWarmQueue.wireHistory == ("a" * 64) and .receiver == "eks-fleet-receiver" and
        (.trustedPublicKey | startswith("fixture-1:"))' >/dev/null || return 1
      echo "$tid" >> recovered
      cat "issued-$lane"
      if [[ ${LOST_REPLY:-} == "$tid" ]]; then return 1; fi ;;
    'get pods -l app.kubernetes.io/name=gateway -o json')
      jq -n 'def gateway: {metadata:{annotations:{"hydra.io/registration":"registration-v2"}},
                   status:{conditions:[{type:"Ready",status:"True"}]}}; {items:[gateway,gateway]}'"${GATEWAY_FILTER:-}" ;;
    'get pods -l app.kubernetes.io/name=coordinator -o json')
      echo '{"items":[{"metadata":{"name":"leader"},"status":{"conditions":[{"type":"Ready","status":"True"}]}}]}' ;;
    'exec leader -c scheduler -- /bin/timeout --kill-after=2s 30s '*)
      shift 8
      [[ $# == 5 && $1 == /bin/hydra-scheduler-postgres && $2 == inspect-assignment-managed-warm-group &&
         $3 =~ ^/run/hydra/config/lane-([ab])-schedule\.json$ && $5 == --single-selection ]] || return 1
      local lane=${BASH_REMATCH[1]} tid=$4
      # Keep these IDs strings: normal invocation numbers exceed 2^53.
      local row
      row=$(jq -nce --arg jobset "$lane" --arg trigger "$tid" '
        {project:"demo",$jobset,$trigger,invocation:"100000000000000001",request:"9223372036854775809",
         state:"pending",generation:"0",winning:"1000301",occupied:["1301"],assignments:[
           {assignment:0,operation:"1000301",held:true,claimant:"1301",launch:null,actor:null,quiet:null}]} |
        if $trigger == "second" then .assignments[0] += {launch:"claimed",actor:"gone"} else . end'"${READ_FILTER:-}") || return 1
      # Corrupt the transport only after encoding: jq would collapse duplicate keys.
      case ${READ_FRAME:-valid} in
        valid) printf '%s\n' "$row" ;;
        duplicate) printf '{"project":"wrong",%s\n' "${row#\{}" ;;
        nested) printf '%s\n' "${row/\"held\":true/\"held\":false,\"held\":true}" ;;
        multiple) printf '%s\n' "$row" "$row" ;;
        oversized) printf '%s%65536s\n' "$row" '' ;;
        absent) return 127 ;;
        *) return 1 ;;
      esac
      return "${READ_EXIT:-0}" ;;
    'exec leader -c scheduler -- '*)
      if [[ $6 == /bin/hydra-replan-*-v2 && ${OLD_IMAGE:-no} == yes ]]; then
        echo 'old coordinator lacks the safe entrypoint' >&2; return 127
      fi
      echo "${*:6}" >> replans
      printf '%s\n' "$REPLAN_RESPONSE"
      return "${REPLAN_EXIT:-0}" ;;
    *) echo "Unexpected kubectl action: $*" >&2; return 1 ;;
  esac
}
curl() {
  [[ $1 == -fsS && $2 == https://example.invalid/api/v1/* ]] || return 1
  case ${2#*/api/v1/} in
    ready) echo '{"ready":true}' ;;
    jobsets/demo/[ab]/ready)
      if [[ $2 == */"${UNREADY:-none}"/ready ]]; then echo '{"ready":false}'; else echo '{"ready":true}'; fi ;;
    *) return 1 ;;
  esac
}
python3() {
  if [[ $1 == */replan.py || ( $1 == */smoke.py && $2 != burst ) ]]; then command python3 "$@"; return; fi
  if [[ ${2:-} == */control-install.py && $3 == verify ]]; then
    # The standalone control tests exercise the verifier. Here follow the
    # operator's original record + image pair all the way to its workload List.
    jq -e --arg c "$IMAGE" --arg w "$WORKER_IMAGE" '
      [.items[] | select(.kind=="Deployment") | .spec.template.spec.containers[]] |
      any(.[]; .name=="planner") and any(.[]; .name=="staging") and ([.[]|select(.name=="worker").image]==[$w,$w,$w]) and
      ([.[]|select(.name=="evaluator").image]==[$c,$c])' >/dev/null || return 1
    if [[ -n ${DRIFT:-} ]]; then echo 'Live template drift' >&2; return 1; fi
    return 0
  fi
  [[ $1 == */smoke.py && $2 == burst && $3 == https://example.invalid ]] || return 1
  printf '%s\n' "$1" >submitted
  jq -nc 'def run($l;$t): {lane:$l,triggerId:$t,epoch:"21",runId:(if $l=="a" then 1 else 1001 end),path:("/nix/store/"+("0"*32)+"-"+$l)};
    [run("a";"first"),run("b";"second")]'
}
nix() {
  if [[ $3 == store && $4 == verify ]]; then
    local base
    base="/nix/store/$(printf '%032d' 0)"
    [[ $* == *"-- $base-a $base-b" ]]
  else
    command nix "$@"
  fi
}
export -f namespaced curl python3 nix
# A protocol-level one-slot group is not a redundant deployment.
jq 'del(.builder_pools.steady, .worker_capacity.steady)' multi.json >settings.json
refuse 'Deployment requires at least two logical workers' "${op[@]}" status --url https://example.invalid
jq 'del(.builder_pools.burst, .worker_capacity.burst) |
    .builder_pools.steady.max_nodes = 1 | .worker_capacity.steady.max_size = 1' multi.json >settings.json
refuse 'Installation requires capacity for at least two builder nodes' "${install[@]}"
echo 'Refused two cold logical workers capped at one builder node'
mv multi.json settings.json
"${op[@]}" status --url https://example.invalid >status.log
sed -n '/^\[$/,/^\]$/p' status.log | jq -e '
  map([.name,.claimant,.warm]) == [["worker-burst-1","1301",true],
    ["worker-steady-1","1701",false],["worker-steady-2","1702",false]]' >/dev/null
replacement='{"action":"replanned","claimant":"1702","operation":"1000702","assignment":1}'
inspect=("${op[@]}" inspect-assignment --lane b --trigger-id first)
retire=("${op[@]}" replan-unused --lane b --trigger-id first --claimant 1301)
lost=("${op[@]}" replan-lost --lane b --trigger-id second --claimant 1301 --vanished-pod-uid gone)
replace_unused=("${retire[@]}" --fallback 1702)
replace_lost=("${lost[@]}" --fallback 1702)
# Older images must never fall back to the legacy, unguarded scheduler command.
refuse_old() {
  : >replans
  OLD_IMAGE=yes REPLAN_RESPONSE=$replacement refuse 'Unconfirmed replan' "$@"
  grep -q 'old coordinator lacks the safe entrypoint' err
  [[ ! -s replans && ! -s out ]]
}
refuse_old "${replace_unused[@]}"
REPLAN_RESPONSE=$replacement "${replace_unused[@]}" >reply
grep -Fxq "$replacement" reply
REPLAN_RESPONSE='{"action":"replanned","claimant":"1701","operation":"1000701","assignment":1}' \
  "${op[@]}" replan-lost --lane a --trigger-id second --claimant 1301 --vanished-pod-uid gone --fallback 1701
for invalid in 1301 19 20 1703; do
  refuse 'distinct configured claimant IDs' "${op[@]}" replan-unused --lane b --trigger-id x --claimant 1301 --fallback "$invalid"
done
diff -u - replans <<'REPLANS'
/bin/hydra-replan-unused-v2 /run/hydra/config/lane-b-schedule.json first 1301 1702 --require-replacement
/bin/hydra-replan-lost-v2 /run/hydra/config/lane-a-schedule.json second 1301 gone 1701
REPLANS
# A successful exec alone does not establish successful reassignment.
# Never retry the write on a lost or indeterminate response.
refuse_reply() {
  local reply=$1 reason=$2; shift 2
  : >replans
  REPLAN_RESPONSE=$reply refuse "$reason" "$@"
  [[ ! -s out && $(wc -l <replans) == 1 ]]
}
# Diagnostic and preflight use the same read-only protocol. No bad
# snapshot or connection failure may reach the mutating command.
# A released pending grant is a valid observation, not an authorization.
closed=' | .occupied=[] | .assignments[0].held=false'
joined="$closed"' | .assignments[0] += {launch:"retired-claimed",quiet:"whole-action-joined"}'
READ_FILTER=$joined \
  "${op[@]}" inspect-assignment --lane a --trigger-id second | jq -e '
    .state=="pending" and .assignments[0].held==false and .assignments[0].actor=="gone"' >/dev/null
: >replans
"${inspect[@]}" >snapshot
jq -e '.lane == "b" and .trigger == "first" and (has("project") or has("jobset") | not) and
  .invocation == "100000000000000001" and .request == "9223372036854775809" and
  .assignments[0].launch == null' snapshot >/dev/null
quoted=$'-trigger with \' spaces\n* --single-selection'
"${op[@]}" inspect-assignment --lane a --trigger-id "$quoted" | jq -e --arg id "$quoted" '
  .lane == "a" and .trigger == $id' >/dev/null
refuse_observation() {
  local filter=$1; shift
  : >dispatches
  READ_FILTER=$filter REPLAN_RESPONSE=retired-unused refuse 'No retirement sent' "$@"
  [[ ! -s out && ! -s replans && $(<dispatches) == exec ]]
}
# Only the latest joined or retired-unused operation can request a new assignment.
quiesced=("${op[@]}" replan-quiesced --lane b --trigger-id second --claimant 1301)
refuse_options() {
  REPLAN_RESPONSE=${REPLAN_RESPONSE:-$replacement} refuse "$@"
  [[ ! -s replans ]]
}
READ_FILTER=$joined refuse_options 'Usage:' "${quiesced[@]}"
quiesced+=(--fallback 1702)
for bad in '' "$closed" "$joined | .state=\"succeeded\"" "$joined | .winning=null" \
    "$joined | .occupied=[\"1702\"]" "$joined | .assignments[0].actor=null" \
    "$joined | .assignments[0].quiet=null" "$joined | .assignments[0].quiet=\"timeout\""; do
  refuse_observation "$bad" "${quiesced[@]}"
done
gone="$closed"' | .assignments[0] += {launch:"retired-claimed",quiet:"pod-terminated:gone"}'
# Only an already recorded termination and an independently supplied
# *matching* actor may follow this path. This sends no new loss assertion.
refuse_observation "$gone" "${quiesced[@]}"
refuse_observation "$gone" "${quiesced[@]}" --vanished-pod-uid other
resume=("${quiesced[@]}" --vanished-pod-uid gone)
for bad in "$joined" "$closed" "$gone | .assignments[0].actor=\"other\"" \
    "$gone | .assignments[0].quiet=\"pod-terminated:other\"" \
    "$gone | .assignments[0].quiet=\"timeout\"" \
    "$gone | .assignments[0].held=true | .occupied=[\"1301\"]"; do
  refuse_observation "$bad" "${resume[@]}"
done
READ_FILTER=$gone refuse_options 'at most one --vanished-pod-uid' "${resume[@]}" --vanished-pod-uid gone
refuse_options 'Usage:' "${retire[@]}" --vanished-pod-uid gone
refuse_old "${replace_lost[@]}"
READ_FILTER=$joined refuse_old "${quiesced[@]}"
READ_FILTER=$gone REPLAN_RESPONSE=$replacement "${resume[@]}" | jq -e '.assignment == 1' >/dev/null
READ_FILTER=$joined REPLAN_RESPONSE=$replacement "${quiesced[@]}" | jq -e '.assignment == 1' >/dev/null
READ_FILTER="$closed"' | .assignments[0].launch="retired-unused"' REPLAN_RESPONSE=$replacement \
  "${op[@]}" replan-quiesced --lane b --trigger-id first --claimant 1301 --fallback 1702 | jq -e '.assignment == 1' >/dev/null
diff -u - replans <<'REPLANS'
/bin/hydra-replan-quiesced-v2 /run/hydra/config/lane-b-schedule.json second 1301 1702
/bin/hydra-replan-quiesced-v2 /run/hydra/config/lane-b-schedule.json second 1301 1702
/bin/hydra-replan-quiesced-v2 /run/hydra/config/lane-b-schedule.json first 1301 1702
REPLANS
READ_FILTER=$joined refuse_reply fallback-unavailable 'guard refused' "${quiesced[@]}"
READ_FILTER=$joined refuse_reply fallback-occupied 'guard refused' "${quiesced[@]}"
READ_FILTER=$joined refuse_reply retired-claimed 'Unconfirmed replan' "${quiesced[@]}"
READ_FILTER=$joined REPLAN_EXIT=1 refuse_reply "$replacement" 'Unconfirmed replan' "${quiesced[@]}"
: >replans
for bad in '.state="succeeded"' '.trigger="different"' '.project="wrong"' '.jobset="a"' '.winning="82"' \
           'del(.project)' '.lane="b"' '.lane="b" | del(.project,.jobset)' '.invocation=42' '.request=42' '.generation="1"' '.occupied=[]' \
           '.assignments[0].claimant="1701"' '.assignments[0].held=false' '.assignments=[]' \
           '.assignments[0] += {launch:"claimed",actor:"late"}' '.assignments += .assignments'; do
  refuse_observation " | $bad" "${retire[@]}"
done
refuse_observation ' | .assignments[0].actor="other"' "${lost[@]}"
refuse_observation ' | .assignments[0].quiet="whole-action-joined"' "${lost[@]}"
check_fallback() {
  local result=$1; shift
  refuse_observation ' | .occupied += ["1702"]' "$@" --fallback 1702
  REPLAN_RESPONSE=$result refuse_options 'Usage:' "$@" --fallback ''
  refuse_options 'at most one --fallback' "$@" --fallback 1701 --fallback 1702
}
check_fallback retired-unused "${retire[@]}"
check_fallback retired-claimed "${lost[@]}"
READ_EXIT=1 refuse_observation '' "${lost[@]}"
READ_EXIT=1 refuse_observation '' "${inspect[@]}"
for frame in duplicate nested multiple oversized absent; do
  READ_FRAME=$frame refuse_observation '' "${retire[@]}"
done
for bad in 'del(.state,.winning)' '.assignments=[null]' '.assignments[0].held=1' '.assignments[0].actor="ghost"'; do
  refuse_observation " | $bad" "${inspect[@]}"
done
# A previous operation (including a refused proposal) cannot be the
# fallback. A new operation must get the next assignment.
next=' | .assignments = [(.assignments[0] + {operation:"1000701",claimant:"1701",held:false,launch:"retired-unused"}),
        (.assignments[0] + {assignment:1})]'
refuse_observation "$next" "${retire[@]}" --fallback 1701
refuse_observation ' | .assignments += [(.assignments[0] + {operation:"1000702",claimant:"1702",held:false,assignment:null})]' "${replace_unused[@]}"
# The current grant is valid; a contradictory earlier launch must still
# prevent a second retirement. No unretired or silently released history.
for invalid in '{launch:null}' '{launch:"claimed",actor:"lost"}' \
    '{launch:"retired-claimed",actor:"lost",quiet:null}' \
    '{launch:"retired-claimed",actor:"lost",quiet:"pod-terminated:other"}'; do
  refuse_observation "$next | .assignments[0] += $invalid" "${replace_unused[@]}"
done
READ_FILTER=$next REPLAN_RESPONSE=$(jq '.assignment=2' <<< "$replacement") "${replace_unused[@]}" | jq -e '.assignment==2' >/dev/null
refuse_reply fallback-occupied 'guard refused' "${replace_unused[@]}"
refuse_reply fallback-unavailable 'guard refused' "${replace_unused[@]}"
refuse_reply claimed 'raced a claim' "${replace_unused[@]}"
refuse_reply unrecorded 'No recorded claim' "${replace_lost[@]}"
refuse_reply retired-claimed 'without replacement' "${replace_lost[@]}"
refuse_reply retired-unused 'without replacement' "${replace_unused[@]}"
REPLAN_RESPONSE=retired-claimed "${lost[@]}"
REPLAN_RESPONSE=retired-unused "${retire[@]}"
for bad in '' retired-claimed "$replacement"$'\nclaimed' "${replacement/1702/1701}" "${replacement/1000702/1000701}" \
  "$(jq '.assignment=2' <<< "$replacement")" "$(jq '.assignment=true' <<< "$replacement")" "$(jq '.assignment=0' <<< "$replacement")" \
  '{"claimant":"1701","action":"replanned","claimant":"1702","operation":"1000702","assignment":1}'; do
  refuse_reply "$bad" 'Unconfirmed replan' "${replace_unused[@]}"
done
refuse_reply "$replacement" 'Unconfirmed replan' "${retire[@]}"
REPLAN_EXIT=1 refuse_reply "$replacement" 'Unconfirmed replan' "${replace_unused[@]}"

# Build a complete pooled record for the actual workload renderer. Keep
# the registered histories independent from the placements in the site plan.
# shellcheck source=scripts/deploy-eks-fleet.sh
source "$installer"
# shellcheck source=examples/eks-fleet/deploy.sh
source "$EKS_FILES/deploy.sh"
RECEIPTS=$PWD/fleet-receipts.json
IMAGE=$image
site_inputs() { jq -c '.shared_evaluation //= false | .cache=null' settings.json; }
HYDRA_RENDER=$(site_inputs) HYDRA_RECORD=$TEST_RECEIPTS nix_eval '
  f.setupAConfig { authorityA = r.receiptA.managedWarmQueue.rule.authority; }' >setup.json
jq --arg pub "$pub" --arg revision "$HYDRA_REVISION" --arg controller "$image" --arg worker "$worker_image" \
   --slurpfile cfg settings.json --slurpfile setup setup.json '
  (.receiptA,.receiptB).managedWarmQueue |= (.wireHistory=("a"*64) |
    .rule.placements=$setup[0].rule.placements | .destination.resourceLimits=$setup[0].realizationResourceLimits) |
  .receiptB.managedWarmQueue.evaluator |= (.evaluationOrigin=("5"*64) | .realizationOrigin=("6"*64)) |
  {version:2,bindings:($cfg[0] | {cluster,endpoint,region,writer,cache_bucket,cacheKey:$pub,
     release:{$revision,$controller,$worker},staging:{key:$pub,url:"",netrc:null,ca:null}}),
   authorities:[.receiptA,.receiptB | .managedWarmQueue.rule.authority],successors:{a:"b",b:"a"},
   sources:{a:{source:"/nix/store/source/a.nix"},b:{source:"/nix/store/source/b.nix"}},
   receipt_a:.receiptA,receipt_b:.receiptB}' "$TEST_RECEIPTS" >fixture-record
seal_record() {
  local fingerprint
  fingerprint=$(HYDRA_RENDER=$(site_inputs) HYDRA_RECORD="$PWD/$1" nix_eval 'f.installationFingerprint {
    receiptA = r.receipt_a; receiptB = r.receipt_b; inherit (r) authorities;
  }')
  jq --argjson fp "$fingerprint" '.safety_fingerprint=$fp' "$1" >"$RECEIPTS"
}
seal_record fixture-record
writers=$(jq -cn --arg image "$image" 'def writer($l):
  {uid:("original-"+$l),image:$image,args:[("bootstrap-fleet-"+$l+"-v1"),($l*64)]};
  {a:writer("a"),b:writer("b")}')
echo '[{"lane":"a","scope":"aa"},{"lane":"b","scope":"bb"}]' >scopes
witness() {
  local lane proof
  for lane in a b; do
    jq -c --arg l "$lane" '.[$l] | del(.uid) + {context:("c"*64)}' <<< "$writers" > "fleet-bootstrap-$lane.started"
  done
  proof=$(bootstrap_proof fleet-receipts.json "$writers")
  jq -cn --argjson writers "$writers" --arg proof "$proof" '{writers:$writers,proof:$proof}' >fleet-bootstrap.complete
  HYDRA_RENDER=$(site_inputs) roster_request "$RECEIPTS"
  echo "$ROSTER_ID" >fleet-roster.started
  echo original >fleet-roster.uid
  printf '%s:%s:original:%s\n' "$(roster_sha <fleet-receipts.json)" "$(<fleet-roster.started)" "$(roster_sha < scopes)" >fleet-roster.complete
}
witness
# Add only API state to the packaged objects. Pin the three expected names
# independently of the renderer; only the burst worker is warm.
jq -n '["worker-steady-1","worker-steady-2","worker-burst-1"] | map({key:.,value:("uid-"+.)}) | from_entries' >worker-deployments.json
(
  export HYDRA_WARM='["worker-burst-1"]' HYDRA_RENDER HYDRA_RECORD=$RECEIPTS IMAGE WORKER_IMAGE=$worker_image
  HYDRA_RENDER=$(site_inputs)
  HYDRA_STAGING=$(jq -c .bindings.staging "$RECEIPTS") render_workers | jq '
    .items |= (map(select(.kind=="Deployment") | .metadata.uid=("uid-"+.metadata.name) |
      .status.readyReplicas=.spec.replicas) | sort_by(.metadata.name))' >good-workers
  jq -e '[.items[] | [.metadata.name, .spec.template.spec.nodeSelector["hydra.io/builder"], .spec.replicas]] ==
    [["worker-burst-1","burst",1],["worker-steady-1","steady",0],["worker-steady-2","steady",0]]' good-workers >/dev/null
  # The packaged DNS observer is also the operator's read-only recheck. Do not
  # let a late transport error, a changed binding or multiple targets leak an
  # apparently usable tfvars document. No Route 53 writer belongs in install.
  if grep -Fq 'change-resource-record-sets' "$installer" "${DNS_OBSERVER:?}"; then exit 1; fi
  export DNS_SETTINGS='{"cluster":"fixture","region":"us-east-2","endpoint":"https://fixture.example.invalid",
    "vpc_id":"vpc-12345678","vpc_cidr":"10.42.0.0/16","alb_role_arn":"arn:aws:iam::123456789012:role/fixture-alb",
    "hostname":"hydra.example.internal","route53_zone_id":"ZPRIVATE","unrelated":"omit",
    "certificate_arn":"arn:aws:acm:us-east-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"}'
  HYDRA_CONTROL='{}' HYDRA_RENDER=$(jq -c --argjson dns "$DNS_SETTINGS" '. + $dns' <<< "$HYDRA_RENDER") \
    render_controls "$(<worker-deployments.json)" >controls
  jq -e '
      .items[] | select(.kind=="Ingress") | .metadata.uid="uid-1" |
      .metadata.annotations["kubectl.kubernetes.io/last-applied-configuration"]="{}" |
      .status.loadBalancer.ingress=[{hostname:"internal-fixture.us-east-2.elb.amazonaws.com"}]' <controls >rendered-ingress
  # The same pooled workers and even a matching local backup cannot
  # override a scaler that retained the original physical worker identities.
  KCTL=(namespaced)
  jq '.items[1].spec.replicas=2' good-workers >deployments.json
  refuse 'Mismatched worker Deployment' check_worker_set
  jq --slurpfile controls controls '.items += [$controls[0].items[] |
    select(.kind=="Deployment" and .metadata.name=="scaler")]' good-workers >deployments.json
  check_worker_set
  mv worker-deployments.json pins
  refuse 'Missing worker UID record' check_worker_set
  jq '."worker-steady-1"="replacement"' pins >worker-deployments.json
  jq '.items[1].metadata.uid="replacement"' deployments.json >new
  mv new deployments.json
  refuse 'do not match the installed scaler' check_worker_set
  mv pins worker-deployments.json
  cp good-workers deployments.json

  export CONTEXT_REPLY=https://fixture.example.invalid INGRESS
  INGRESS=$(<rendered-ingress)
  # shellcheck disable=SC2329 # Called by the observer subprocess.
  namespaced() {
    case "$*" in
      'wait --timeout=5m --for=jsonpath={.status.loadBalancer.ingress[0].hostname} ingress/gateway') return "${WAIT_EXIT:-0}" ;;
      'get ingress gateway -o json') echo "$INGRESS"; return "${INGRESS_EXIT:-0}" ;;
      *) return 1 ;;
    esac
  }
  export -f namespaced
  observe() { "$BASH" "$DNS_OBSERVER" fixture <<< "$DNS_SETTINGS"; }
  binding=$(observe)
  jq -e --argjson f "$DNS_SETTINGS" '. == {fleet:($f | del(.unrelated)),
    ingress:{uid:"uid-1",dns_name:"internal-fixture.us-east-2.elb.amazonaws.com"}}' <<< "$binding" >/dev/null
  refuse_dns() {
    if binding=$(observe 2>/dev/null) || [[ -n $binding ]]; then echo "Unexpected DNS inputs: $1" >&2; exit 1; fi
  }
  # Build each mutation outside the refusal check: a broken filter must fail the test.
  for change in '.metadata.deletionTimestamp="now"' '.kind="Service"' \
      '.spec.ingressClassName="other"' '.metadata.annotations["kubernetes.io/ingress.class"]="other"' \
      '.spec.rules[0].host="other.example.invalid"' '.spec.rules={only:.spec.rules[0]}' \
      '.spec.rules[0].http.paths[0].path="/"' \
      '.spec.rules[0].http.paths[0].backend.service.name="other"' \
      'alb("certificate-arn"; "other")' 'alb("group.name"; "shared")' \
      'alb("scheme"; "internet-facing")' 'alb("target-type"; "instance")' \
      'alb("listen-ports"; ([{HTTPS:443},{HTTP:80}]|tojson))' 'alb("listen-ports"; ([{HTTPS:"443"}]|tojson))' \
      'alb("ssl-policy"; "ELBSecurityPolicy-2016-08")' \
      'alb("healthcheck-path"; "/")' 'alb("success-codes"; "200-499")' \
      'alb("load-balancer-attributes"; "routing.http.drop_invalid_header_fields.enabled=false")' \
      'alb("inbound-cidrs"; "0.0.0.0/0")' 'del(.metadata.annotations["alb.ingress.kubernetes.io/inbound-cidrs"])' \
      'alb("security-groups"; "sg-12345678")' \
      '.status.loadBalancer.ingress=[]' '.status.loadBalancer.ingress[0].hostname=" "' \
      '.status.loadBalancer.ingress |= . + .' '., .'; do
    changed=$(jq 'def alb($key; $value): .metadata.annotations["alb.ingress.kubernetes.io/" + $key]=$value; '"$change" rendered-ingress)
    INGRESS=$changed refuse_dns "$change"
  done
  CONTEXT_REPLY=https://other.example.invalid refuse_dns context
  WAIT_EXIT=1 refuse_dns timeout
  INGRESS_EXIT=1 refuse_dns lost_ingress
  CURRENT_FLEET=$(jq '.route53_zone_id="ZOTHER"' <<< "$DNS_SETTINGS") refuse_dns zone
  CURRENT_FLEET=$(jq '.vpc_cidr="10.43.0.0/16"' <<< "$DNS_SETTINGS") refuse_dns changed_cidr
  TOFU_EXIT=1 refuse_dns lost_output
  DNS_SETTINGS=$(jq '.hostname=null' <<< "$DNS_SETTINGS") refuse_dns disabled
)

smoke=("${op[@]}" smoke --url https://example.invalid --signing-key signing-key)
refuse_smoke() {
  local reason=$1; shift
  refuse "$reason" "${smoke[@]}" "$@"
  [[ ! -e submitted ]]
}
for lane in a b; do
  reason="Gateway not ready: /api/v1/jobsets/demo/$lane/ready"
  UNREADY=$lane refuse_smoke "$reason"
  UNREADY=$lane refuse "$reason" "${op[@]}" status --url https://example.invalid/
done
for gw in ' | .items=[]' ' | del(.items[0].metadata.annotations)' \
          ' | .items[1].metadata.annotations["hydra.io/registration"]="registration-v1"' \
          ' | .items[].status.conditions[0].status="False"' ' | .metadata.continue="more"'; do
  GATEWAY_FILTER=$gw refuse_smoke 'Expected ready registration-v2 gateways'
done
echo "Refused three old coordinator writes and five unconfirmed gateway rollouts"
"${smoke[@]}" >smoke.log
# Real client and profile renderer. Stub the helper, including a lost reply
# after it emitted the complete expected output, and the burst above.
reader=$(<submitted)
rm submitted
digest_error='must be an immutable digest'
refuse_smoke "$digest_error" --image ""
refuse_smoke "$digest_error" --image "$image" --image ""
refuse_smoke "$digest_error" --image not-a-digest --image "$image"
# Repository punctuation is literal, not a regular expression.
refuse_smoke "$digest_error" --image "${image/example.invalid/exampleXinvalid}"
refuse_smoke 'at most one --image' --image "$image" --image "$image"
echo 'Rejected ambiguous, foreign or empty smoke images before submission'
path="/nix/store/$(printf '%032d' 0)-a"
receipt=$(jq -nc --arg path "$path" '{status:"confirmed",path:$path,closureSha256:("b" * 64),narSize:120,
  narHash:"sha256-knb9U7Sdy/YWj4gjrvFIevLuTiMEt+5kEtunmYK5CoY=",
  reference:({destination:"eks-fleet-receiver",directory:"/tmp/recovery",identity:("c"*64),
              key:("published-" + ("a"*64) + "-9223372036854775809-0-1")}|tojson)}')
history=$(printf 'a%.0s' {1..64})
command python3 "$reader" recover "$history" "$path" <<<"$receipt" | jq -e --argjson r "$receipt" '. == $r' >/dev/null
refuse 'recovered output differs' command python3 "$reader" recover "$history" "$path-other" <<<"$receipt"
[[ ! -s out ]]
recover_cmd=("${op[@]}" recover-cache --image "$image" --lane a --trigger-id first --signing-public-key "$pub")
refuse_recovery() {
  refuse "$1" "${recover_cmd[@]}"
  [[ ! -s out ]]
}
printf '%s\n' "$receipt" >issued-a
refuse_recovery 'Missing or changed immutable recovery'
echo changed >receiver.uid
refuse_recovery 'Missing or changed immutable recovery'
echo reader >receiver.uid
ACCOUNT_FILTER=' | .metadata.annotations["iam.gke.io/gcp-service-account"]="wrong"' refuse_recovery 'changed cache reader identity'
refuse 'original Hydra revision' "${recover_cmd[@]/$image/$worker_image}"
refuse 'Different recovery site or signing key' "${recover_cmd[@]:0:${#recover_cmd[@]}-1}" wrong-key
[[ ! -e recovered ]]
check_recovery() {
  "${recover_cmd[@]}" | jq -e --argjson r "$receipt" '. == $r' >/dev/null
  [[ $(<recovered) == first && ! -e submitted ]]
}
check_recovery
if LOST_REPLY=first "${recover_cmd[@]}" >out 2>err || [[ -s out ]]; then exit 1; fi
[[ $(wc -l < recovered) == 2 ]]
# Compare the whole argv in the Pod override, including trailing newlines.
for id in $'first\nsecond' $'-e\t"quoted" \\ id\n'; do
  FIRST_TRIGGER=$id "${op[@]}" recover-cache --image "$image" --lane a --trigger-id "$id" \
    --signing-public-key "$pub" | jq -e --argjson r "$receipt" '. == $r' >/dev/null
done
for bad in '' "$receipt"$'\n'"$receipt"; do
  printf '%s\n' "$bad" >issued-a
  refuse_recovery 'expected exactly one recovery receipt'
done
printf '{"status":"failed",%s\n' "${receipt:1}" >issued-a
refuse_recovery 'duplicate JSON field'
jq -c '.reference |= (fromjson | .key |= sub("published-a";"published-f") | tojson)' <<<"$receipt" >issued-a
refuse_recovery 'wrong recovery registry or history'
jq -c 'del(.narHash)' <<<"$receipt" >issued-a
refuse_recovery 'missing artifact evidence'
# The packaged smoke command must consume both triggers in order. A
# valid-looking prefix cannot make a failed second helper successful.
printf '%s\n' "$receipt" >issued-a
second_receipt() {
  jq -c --arg suffix "$1" '.path |= sub("-a$";"-b") |
    .reference |= (fromjson | .key |= sub("5809-0-1$";$suffix) | tojson)' issued-a >issued-b
}
second_receipt 5810-0-0
pair=("${smoke[@]}" --image "$image")
check_pair() {
  "${pair[@]}" >response
  grep -q 'Builds succeeded' response
  [[ $(<recovered) == $'first\nsecond' && $(grep -c '"status":"confirmed"' response) == 2 ]]
}
: >recovered
check_pair
refuse_pair() {
  : >recovered
  if "${pair[@]}" >response 2>err; then echo "Accepted inconsistent smoke recoveries: $1" >&2; exit 1; fi
  [[ $(<recovered) == $'first\nsecond' ]]
  if grep -Eq 'Builds succeeded|confirmed' response; then exit 1; fi
}
LOST_REPLY=second refuse_pair interrupted
cp issued-a issued-b
refuse_pair crossed-path
grep -q 'recovered output differs' err
# Even with matching paths, neither the same winner nor a different attempt
# of the same request can count as the second build.
for winner in 5809-0-1 5809-0-2; do
  second_receipt "$winner"
  refuse_pair "$winner"
  grep -q 'two distinct managed requests' err
done
second_receipt 5810-0-0
echo 'Smoke verified both lanes and refused a lost second reply, path mismatch and repeated winner'
rm recovered submitted
cp fleet-receipts.json good-record
for change in '.wireHistory = ("b"*64)' '.scope = ("a"*64)' '.destination.ledgerHistory = ("d"*32)' \
              '.evaluator.registry.service = "source_a"' '.evaluator.ledger.serviceFile = "other"' 'del(.rule)' '. = {wireHistory}'; do
  jq ".receipt_b.managedWarmQueue |= ($change)" good-record >fleet-receipts.json
  reason='wrong lane|different execution group|recovery profile'
  refuse_recovery "$reason"
  refuse "$reason" "${pair[@]}"
  [[ ! -e recovered && ! -e submitted ]]
done
echo 'Seven malformed, misrouted or inconsistent saved lanes refused before submission and recovery'
cp good-record fleet-receipts.json
cp signing-key real-key
nix --extra-experimental-features nix-command key generate-secret --key-name fixture-1 >different-key
refuse_submission() {
  refuse "$1" "${smoke[@]}"
  [[ ! -e submitted && ! -e recovered ]]
  refuse "$1" "${pair[@]}"
  [[ ! -e submitted && ! -e recovered ]]
}
refuse_record() {
  jq "$1" good-record >fleet-receipts.json
  witness
  refuse_submission "$2"
}
for bad in '.status.conditions[0].status="False"' '.spec.unschedulable=true' '.metadata.deletionTimestamp="now"'; do
  NODE_FILTER=" | .items[0] |= ($bad)" refuse_submission 'Builder nodes'
done
DRIFT=1 refuse_submission 'Live template drift'
CONTROL_CASE=ready refuse_submission 'Different service or builder profile'
SCOPE_FILTER=reverse refuse_submission 'Roster checkpoint|scope'
SCOPE_FILTER='.[1].scope="ef"' refuse_submission 'Roster checkpoint'
SCOPE_EXIT=72 refuse_submission 'Could not observe'
mv fleet-roster.uid withheld
refuse_submission 'missing original roster Pod UID'
echo replacement >fleet-roster.uid
refuse_submission 'mismatched roster witnesses'
mv withheld fleet-roster.uid
echo not-a-key >signing-key
refuse_submission 'error:'
cp different-key signing-key
refuse_submission 'installation or signing key'
cp real-key signing-key
refuse_record '.authorities |= reverse' 'wrong paired journal bindings'
refuse_record '.successors.a="a"' 'wrong paired journal bindings'
refuse_record '.bindings.release.revision=("0"*40)' 'original Hydra revision'
for field in cluster endpoint region writer cache_bucket cacheKey; do
  refuse_record ".bindings.$field=\"other\"" 'installation or signing key'
done
refuse_record '.receipt_b.managedWarmQueue.evaluator.ledgerHistory=("f"*32)' 'fingerprint mismatch'
cp good-record fleet-receipts.json
refuse_submission 'mismatched roster witnesses'
witness
printf '%064d\n' 3 >fleet-roster.started
refuse_submission 'mismatched roster witnesses'
rm fleet-roster.complete
refuse_submission 'missing completed roster'
rm fleet-roster.started
refuse_submission 'missing completed roster'
witness
cp good-record fleet-receipts.pending.json
refuse_submission 'conflicting pending installation'
rm fleet-receipts.pending.json
refuse_workers() {
  jq -e "$1" good-workers >deployments.json
  refuse_submission "$2"
}
for change in '.uid="replacement"' '.deletionTimestamp="now"' '.annotations["hydra.io/history"]=("d"*64)' \
              '.annotations["hydra.io/scope"]=("e"*64)'; do
  refuse_workers ".items[2].metadata |= ($change)" 'differ from saved identities'
done
for change in '.paused=true' '.strategy.type="RollingUpdate"' '.template.metadata.labels["hydra.io/claimant"]="999"' \
              '.selector.matchLabels["hydra.io/worker"]="other"' '.template.spec.nodeSelector["hydra.io/builder"]="other"'; do
  refuse_workers ".items[2].spec |= ($change)" 'Mismatched worker Deployment'
done
refuse_workers 'del(.items[1])' 'roster is incomplete'
refuse_workers '.items[1].metadata.uid=.items[0].metadata.uid' 'ambiguous'
refuse_workers '.metadata.continue="more"' 'Incomplete deployment listing'
cp good-workers deployments.json
# Unlike a new submission, historical recovery must not require the
# signer, roster witnesses, live worker identities or new credentials.
rm signing-key fleet-roster.started fleet-roster.complete fleet-roster.uid fleet-bootstrap.complete
mv worker-deployments.json pins
check_recovery
rm recovered
cp real-key signing-key
mv pins worker-deployments.json
# An older receipt can identify an output, never authorize new work.
jq '.version=1' good-record >fleet-receipts.json
refuse_submission 'expected a version 2 installation record'
check_recovery
rm recovered
cp good-record fleet-receipts.json
witness
mv fleet-bootstrap.complete withheld
refuse_submission 'Unconfirmed bootstrap'
mv withheld fleet-bootstrap.complete
# A matching checksum over incomplete or crossed commands is still not evidence.
for bad in 'del(.context)' '.args[0]="bootstrap-fleet-a-v1"' '.image="foreign"'; do
  jq "$bad" fleet-bootstrap-b.started >bad-intent
  mv bad-intent fleet-bootstrap-b.started
  proof=$(jq -cSn --slurpfile a fleet-bootstrap-a.started --slurpfile b fleet-bootstrap-b.started \
      --slurpfile w fleet-bootstrap.complete --slurpfile r fleet-receipts.json \
      '[$a[0],$b[0],$w[0].writers,$r[0]]' | roster_sha)
  jq --arg proof "$proof" '.proof=$proof' fleet-bootstrap.complete >changed-proof
  mv changed-proof fleet-bootstrap.complete
  refuse_submission 'Unconfirmed bootstrap'
  witness
done
for name in hydra-fleet-bootstrap-a hydra-fleet-roster; do
  writer=$(jq -nc --arg name "$name" --arg image "$image" '{items:[{metadata:{name:$name,uid:"changed"},
    spec:{restartPolicy:"Never",containers:[{name:$name,image:$image,args:["bootstrap-fleet-a-v1",("a"*64)]}]},
    status:{phase:"Succeeded",containerStatuses:[{name:$name,restartCount:0,state:{terminated:{exitCode:0}}}]}}]}')
  PODS=$writer refuse_submission 'Conflicting bootstrap Pods|Outstanding roster helper|Unconfirmed bootstrap writer'
  PODS=$(jq '.items[0].status.phase="Failed"' <<< "$writer") refuse_submission 'Unconfirmed bootstrap writer'
done
echo 'Refused malformed signer, mixed deployment and roster, changed worker and history before either smoke mode'

# The recovery identity isn't a setup rule in shared mode. Changing just
# that identity must still invalidate the fingerprint, even with new witnesses.
cp settings.json paired-settings
jq '.shared_evaluation = true' paired-settings >settings.json
jq '.authorities = [("a", "b") | "hydra-journal-v1:" + (. * 64)] |
    .receipt_b.host=.receipt_a.host | .evaluationRouting = "shared-v1" | .successors = {a:"b",b:"b"} |
    (.receipt_a, .receipt_b).managedWarmQueue.rule.authority = .authorities[0] |
    (.receipt_a, .receipt_b).managedWarmQueue.evaluator.resourceLimits = [{name:"cpu",maximum:4}] |
    (.receipt_a, .receipt_b).managedWarmQueue.evaluator.invocationRange.ranges =
      [{authority:"lane-a",first:1,last:1000},{authority:"lane-b",first:1001,last:2000}]' good-record >shared-draft
seal_record shared-draft
witness
check_pair
rm submitted recovered
jq '.authorities[1] = ("hydra-journal-v1:" + ("c" * 64))' fleet-receipts.json >tampered
mv tampered fleet-receipts.json
witness
refuse_submission 'fingerprint mismatch'
cp paired-settings settings.json
cp good-record fleet-receipts.json
witness

echo 'Packaged recovery: exact path, NAR evidence and receiver; no success on ambiguity, history mismatch or lost reply'
refuse_workers '.items[1].spec.replicas = 1 | .items[1].status.readyReplicas = 1' 'Workers are not at'
jq '.worker_capacity.steady.max_size = 1' paired-settings >settings.json
refuse_submission 'Inconsistent builder capacity'
