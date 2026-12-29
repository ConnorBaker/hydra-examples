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
    if [[ $release == hydra-node-autoscaler ]]; then
      jq -e '. == {cloudProvider:"aws", rbac:{serviceAccount:{name:"hydra-node-autoscaler"}},
                   extraArgs:{"scale-down-unneeded-time":"2m"}}' "${10}" >/dev/null || return
    else
      jq -e '. == {serviceAccount:{name:"aws-load-balancer-controller"}}' "${10}" >/dev/null || return
    fi
    jq -e --arg release "$release" '
      if $release == "hydra-node-autoscaler" then
        . == {awsRegion:"us-east-2", autoDiscovery:{clusterName:"demo,x=y", tags:[
          "k8s.io/cluster-autoscaler/enabled", "k8s.io/cluster-autoscaler/demo,x=y", "HydraBuilderGroup"]}}
      else . == {clusterName:"demo,x=y",region:"us-east-2",vpcId:"vpc-abc"} end' >/dev/null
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

# The packaged DNS observer is also the operator's read-only recheck. Do not
# let a late transport error, a changed binding or multiple targets leak an
# apparently usable tfvars document. No Route 53 writer belongs in install.
(
  if grep -Fq 'change-resource-record-sets' "$installer" "${DNS_OBSERVER:?}"; then exit 1; fi
  export DNS_CASE=ok
  export DNS_SETTINGS='{"cluster":"fixture","region":"us-east-2","endpoint":"https://fixture.example.invalid",
    "vpc_id":"vpc-12345678","vpc_cidr":"10.42.0.0/16","alb_role_arn":"arn:aws:iam::123456789012:role/fixture-alb",
    "hostname":"hydra.example.internal","route53_zone_id":"ZPRIVATE","unrelated":"omit",
    "certificate_arn":"arn:aws:acm:us-east-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"}'
  # shellcheck disable=SC2329 # Called by the observer subprocess.
  tofu() {
    [[ $* == '-chdir=examples/eks-fleet output -json eks_fleet' ]] || return 1
    jq --arg c "$DNS_CASE" '
      if $c == "zone" then .route53_zone_id="ZOTHER"
      elif $c == "changed_cidr" then .vpc_cidr="10.43.0.0/16" else . end' <<< "$DNS_SETTINGS"
    [[ $DNS_CASE != lost_output ]]
  }
  # shellcheck disable=SC2329 # Called by the observer subprocess.
  kubectl() {
    [[ $1 == --context && $2 == fixture ]] || return 1
    shift 2
    case "$*" in
      'config view --minify -o jsonpath={.clusters[0].cluster.server}')
        if [[ $DNS_CASE == context ]]; then echo https://other.example.invalid; else echo https://fixture.example.invalid; fi ;;
      '-n hydra-fleet wait --timeout=5m --for=jsonpath={.status.loadBalancer.ingress[0].hostname} ingress/gateway')
        [[ $DNS_CASE != timeout ]] ;;
      '-n hydra-fleet get ingress gateway -o json')
        jq -n --argjson f "$DNS_SETTINGS" --arg c "$DNS_CASE" '
          def alb($key; $value): .metadata.annotations["alb.ingress.kubernetes.io/" + $key]=$value;
          {apiVersion:"networking.k8s.io/v1",kind:"Ingress",
           metadata:{namespace:"hydra-fleet",name:"gateway",uid:"uid-1",annotations:{
             "kubectl.kubernetes.io/last-applied-configuration":"{}",
             "alb.ingress.kubernetes.io/scheme":"internal",
             "alb.ingress.kubernetes.io/target-type":"ip",
             "alb.ingress.kubernetes.io/listen-ports":([{HTTPS:443}]|tojson),
             "alb.ingress.kubernetes.io/ssl-policy":"ELBSecurityPolicy-TLS13-1-2-2021-06",
             "alb.ingress.kubernetes.io/certificate-arn":$f.certificate_arn,
             "alb.ingress.kubernetes.io/healthcheck-path":"/api/v1/ready",
             "alb.ingress.kubernetes.io/success-codes":"200",
             "alb.ingress.kubernetes.io/load-balancer-attributes":"routing.http.drop_invalid_header_fields.enabled=true",
             "alb.ingress.kubernetes.io/inbound-cidrs":$f.vpc_cidr}},
           spec:{ingressClassName:"alb",rules:[{host:$f.hostname,http:{paths:[{path:"/api/v1/",pathType:"Prefix",
             backend:{service:{name:"gateway",port:{number:8080}}}}]}}]},
           status:{loadBalancer:{ingress:[{hostname:"internal-fixture.us-east-2.elb.amazonaws.com"}]}}} |
          if $c == "deleted" then .metadata.deletionTimestamp="now"
          elif $c == "kind" then .kind="Service"
          elif $c == "class" then .spec.ingressClassName="other"
          elif $c == "legacy_class" then .metadata.annotations["kubernetes.io/ingress.class"]="other"
          elif $c == "host" then .spec.rules[0].host="other.example.invalid"
          elif $c == "rules_type" then .spec.rules={only:.spec.rules[0]}
          elif $c == "route" then .spec.rules[0].http.paths[0].path="/"
          elif $c == "service" then .spec.rules[0].http.paths[0].backend.service.name="other"
          elif $c == "cert" then alb("certificate-arn"; "other")
          elif $c == "group" then alb("group.name"; "shared")
          elif $c == "public" then alb("scheme"; "internet-facing")
          elif $c == "target" then alb("target-type"; "instance")
          elif $c == "http" then alb("listen-ports"; ([{HTTPS:443},{HTTP:80}]|tojson))
          elif $c == "port_type" then alb("listen-ports"; ([{HTTPS:"443"}]|tojson))
          elif $c == "tls" then alb("ssl-policy"; "ELBSecurityPolicy-2016-08")
          elif $c == "health" then alb("healthcheck-path"; "/")
          elif $c == "codes" then alb("success-codes"; "200-499")
          elif $c == "attributes" then alb("load-balancer-attributes"; "routing.http.drop_invalid_header_fields.enabled=false")
          elif $c == "cidr" then alb("inbound-cidrs"; "0.0.0.0/0")
          elif $c == "no_cidr" then del(.metadata.annotations["alb.ingress.kubernetes.io/inbound-cidrs"])
          elif $c == "security_groups" then alb("security-groups"; "sg-12345678")
          elif $c == "empty" then .status.loadBalancer.ingress=[]
          elif $c == "malformed" then .status.loadBalancer.ingress[0].hostname=" "
          elif $c == "ambiguous" then .status.loadBalancer.ingress |= . + .
          elif $c == "extra" then ., . else . end'
        [[ $DNS_CASE != lost_ingress ]] ;;
      *) return 1 ;;
    esac
  }
  export -f kubectl tofu
  observe() { "$BASH" "$DNS_OBSERVER" fixture <<< "$DNS_SETTINGS"; }
  binding=$(observe)
  jq -e --argjson f "$DNS_SETTINGS" '. == {fleet:($f | del(.unrelated)),
    ingress:{uid:"uid-1",dns_name:"internal-fixture.us-east-2.elb.amazonaws.com"}}' <<< "$binding" >/dev/null
  for DNS_CASE in context timeout deleted kind class legacy_class host rules_type route service cert group public \
      target http port_type tls health codes attributes cidr no_cidr security_groups \
      empty malformed ambiguous extra lost_ingress zone changed_cidr lost_output disabled; do
    if [[ $DNS_CASE == disabled ]]; then DNS_SETTINGS=$(jq '.hostname=null' <<< "$DNS_SETTINGS"); fi
    if binding=$(observe 2>/dev/null) || [[ -n $binding ]]; then echo "Unexpected DNS inputs: $DNS_CASE" >&2; exit 1; fi
  done
)

mkdir -p examples/eks-fleet
touch examples/eks-fleet/main.tf
nix --extra-experimental-features nix-command key generate-secret --key-name fixture-1 > signing-key
# Role-distinct digest control inspired by Rio Build 59e832144 (Bernardo
# Meurer, Jörg Thalheim and the Rio Contributors); no Rio code is used.
image="example.invalid/hydra@sha256:$(printf '%064d' 0)"
worker_image="example.invalid/hydra@sha256:$(printf '%064d' 1)"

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
    render_workers > rendered-workers
    jq -e --arg worker "$2" --arg control "$1" '
      [.items[] | select(.kind == "Deployment") | .spec.template.spec] |
      length == 2 and all(.[]; [.containers[] | select(.name=="worker").image]==[$worker] and
        [.initContainers[] | select(.name=="object-cache").image]==[$control])' rendered-workers >/dev/null
  }
  check_images "$image" "$worker_image"
  check_images "$worker_image" "$image"
)

namespace() {
  jq -nc --arg uid "${NS_UID-fixture-uid}" --arg phase "${NS_PHASE-Active}" '
    {kind:"Namespace",metadata:{name:"hydra-fleet",uid:$uid},status:{phase:$phase}}'
  [[ ${NS_FAILED:-} != true ]]
}
export -f namespace
export EXPECTED_CONTROL=$image
op=("$installer" --context fixture --state-dir "$PWD")
install=("${op[@]}" install --image "$image" --worker-image "$worker_image" --signing-key signing-key)
# Require the intended refusal, not just a nonzero exit due to bad fixtures.
refuse() {
  local reason=$1; shift
  if "$@" >out 2>err; then echo "Expected refusal: $reason ($*)" >&2; exit 1; fi
  grep -Eq -- "$reason" err || { cat err >&2; exit 1; }
}

tofu() {
  [[ $* == '-chdir=examples/eks-fleet output -json eks_fleet' ]] || return 1
  jq --arg mode "${CONTROL_CASE:-fixed}" --arg routing "${BOOTSTRAP_CASE:-}" '
    (if $routing == "" then . else .shared_evaluation = ($routing == "shared") end) |
    if $mode == "fixed" then . else
      .control_cpu_targets = {gateway:65,highs:70,coordinator:75} |
      (if $mode == "grow" then .listener_cpu_targets = {"eval-a":55,"eval-b":70} else . end) |
      .service_groups = {"fixture-0":"az-a","fixture-1":"az-b"} end' <<'JSON'
{"cluster":"fixture","endpoint":"https://example.invalid","vpc_id":"example",
 "vpc_cidr":"10.0.0.0/16","region":"us-east-2","repository":"example.invalid/hydra",
 "cache_bucket":"fixture","writer":"127.0.0.1","rds_admin_secret_arn":"fixture",
 "worker_capacity":{"worker-a":{"min_size":1,"capacity_type":"ON_DEMAND"},
                    "worker-b":{"min_size":0,"capacity_type":"SPOT"}}}
JSON
}

kubectl() {
  if [[ $* == '--context fixture get namespace hydra-fleet -o json' ]]; then namespace; return; fi
  if [[ -n ${CONTEXT_EXIT:-} ]]; then echo "$*" >>context-requests; fi
  [[ $1 == --context && $2 == fixture ]] || return 1
  shift 2
  if [[ $1 == config ]]; then
    echo "${CONTEXT_REPLY:-https://example.invalid}"
    return "${CONTEXT_EXIT:-0}"
  fi
  [[ $1 == -n && $2 == hydra-fleet ]] || return 1
  shift 2
  case "$*" in
    'get --raw /apis/metrics.k8s.io/v1beta1/nodes')
      if [[ $CONTROL_CASE == empty ]]; then echo '{"kind":"NodeMetricsList","items":[]}'; return; fi
      echo '{"kind":"NodeMetricsList","items":[{"usage":{"cpu":"500m"}}]}'
      [[ $CONTROL_CASE == ready || $CONTROL_CASE == grow ]] ;;
    'get secret '*| 'delete pod hydra-fleet-sources '*) ;;
    'create secret generic '*' --dry-run=client -o json') command kubectl "$@" ;;
    'create secret generic hydra-postgres-bootstrap '*)
      # Reuse the real generated inputs to check all seven rendered services.
      cp "${5#--from-file=pg_service.conf=}" operator.conf || return 1
      echo bootstrap-uid ;;
    'run hydra-fleet-sources '*)
      jq -e '[.spec.volumes[] | select(.secret)] == [] and (.spec.initContainers == null) and
        (.spec.containers[0].args == ["sources-v2"])' \
        <<< "${5#--overrides=}" > /dev/null ;;
    'logs hydra-fleet-sources')
      # Use independently specified source paths and evaluator arguments.
      local probe
      probe=$(jq -nc --arg dir /nix/store/00000000000000000000000000000000-hydra-fleet-jobs '
        def job($lane): {source:($dir + "/" + $lane + ".nix"),
          evaluationArgs:["--impure","--workers","1","--force-recurse","--eval-store","daemon","--max-memory-size","0"]};
        {registration:"registration-v2", sources:{a:job("a"), b:job("b")}}')
      case "${SOURCES_CASE:-new}" in
        old) jq .sources <<< "$probe" ;;
        v1) jq '.registration="registration-v1"' <<< "$probe" ;;
        duplicate) printf '%s\n' "$probe" '{}' ;;
        lost) echo "$probe"; return 1 ;;
        missing) jq '.sources={a:{},b:{}}' <<< "$probe" ;;
        crossed) jq '.sources.b=.sources.a' <<< "$probe" ;;
        different) jq '.sources.b.source |= sub("0000";"1000")' <<< "$probe" ;;
        args) jq '.sources.b.evaluationArgs[2]="2"' <<< "$probe" ;;
        extra) jq '.sources.a.extra=null' <<< "$probe" ;;
        repeated) echo "{\"registration\":\"registration-v1\",${probe#\{}" ;;
        new) echo "$probe" ;;
      esac ;;
    'get pods -o json')
      case ${CAPABILITY:-} in
        previous) echo '{"items":[{"metadata":{"name":"hydra-fleet-bootstrap"}}]}' ;;
        partial) echo '{"metadata":{"continue":"more"},"items":[]}' ;;
        uncertain) echo '{"items":[{"metadata":{"name":"hydra-fleet-bootstrap-a"}}]}' ;;
        *) echo '{"items":[]}' ;;
      esac ;;
    'delete pod hydra-fleet-capability '*) ;;
    'run hydra-fleet-capability '*)
      jq -e '[.spec.volumes[] | select(.secret)] == [] and .spec.initContainers == null and
        .spec.containers[0].args == ["sources-v2","bootstrap-staged-v1"]' \
        <<< "${5#--overrides=}" >/dev/null ;;
    'logs hydra-fleet-capability')
      case ${CAPABILITY:-} in
        legacy) kubectl --context fixture -n hydra-fleet logs hydra-fleet-sources ;;
        duplicate) echo '{}'; echo '{"bootstrap":"staged-v1"}' ;;
        shadowed) echo '{"bootstrap":"unsupported","bootstrap":"staged-v1"}' ;;
        lost) echo '{"bootstrap":"staged-v1"}'; return 19 ;;
        *) echo '{"bootstrap":"staged-v1"}' ;;
      esac ;;
    'get configmaps -o json'|'get replicasets,pods -l hydra.io/autoscale=true -o json') echo '{"items":[]}' ;;
    'get deployments -o json')
      if [[ ${CAPABILITY:-} == paged ]]; then echo '{"metadata":{"continue":"more"},"items":[]}'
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
export -f tofu kubectl python3

# Matching stdout cannot authorize a failed context read. Stop before even
# creating the operator directory, just as for a different endpoint.
context_status=("$installer" --context fixture --state-dir "$PWD/failed-context" status --url https://example.invalid)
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
  tofu -chdir=examples/eks-fleet output -json eks_fleet | jq '
    del(.rds_admin_secret_arn) | .provider="azure" | .profile="kubernetes" |
    .cache={provider,region,bucket:.cache_bucket,account:"fixture",
      tenant:"00000000-0000-0000-0000-000000000001",reader:"00000000-0000-0000-0000-000000000002",
      writer:"00000000-0000-0000-0000-000000000003"} |
    .builder_pools={steady:{id:1,min_nodes:0,max_nodes:2,warm_workers:0,worker_slots:2,capacity_type:"ON_DEMAND"}} |
    .worker_capacity=(.builder_pools | map_values({min_size:.min_nodes,max_size:.max_nodes,capacity_type,warm_workers,worker_slots})) |
    .control_cpu_targets={gateway:65,highs:70,coordinator:75}' >azure.json
  mkdir -p examples/azure/fleet
  touch examples/azure/fleet/main.tf
  tofu -chdir=examples/eks-fleet output -json eks_fleet >aws-db.json
  tofu() {
    case "$*" in
      '-chdir=examples/azure/fleet output -json deployment') cat azure.json ;;
      '-chdir=examples/eks-fleet output -json eks_fleet') cat aws-db.json ;;
      *) return 1 ;;
    esac
  }
  kubectl() {
    [[ $1 == --context && $2 == fixture ]] || return 1
    shift 2
    case "$*" in
      'config view --minify -o jsonpath={.clusters[0].cluster.server}') echo https://example.invalid:443; return ;;
      '-n hydra-fleet get secret hydra-postgres-receiver -o json')
        echo '{"metadata":{"uid":"replacement"},"immutable":true,"type":"Opaque","data":{"ca.pem":"YQ==","pg_service.conf":"YQ=="}}'; return ;;
      'get namespace hydra-fleet -o json')
        if [[ $dbcase == changed || ( $dbcase == swapped && $(tail -1 actions) == Pod ) ]]; then
          NS_UID=changed namespace
        else
          namespace
        fi; return ;;
      'create namespace hydra-fleet -o json')
        echo namespace >>actions
        if [[ $dbcase == namespace ]]; then echo 'Namespace already exists' >&2; return 1; fi
        namespace; return ;;
    esac
    [[ $1 == -n && $2 == hydra-fleet ]] || return 1
    shift 2
    case "$*" in
      'wait --for=create serviceaccount/default --timeout=60s')
        echo account >>actions
        [[ $dbcase != timeout ]] ;;
      'delete pod hydra-fleet-portable --ignore-not-found') ;;
      'run hydra-fleet-portable '*)
        jq -e '(.spec.volumes | all(has("secret") | not)) and
          .spec.containers[0].args == ["sources-v2","cloud-store-v1"]' <<< "${5#--overrides=}" >/dev/null ;;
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
        local path=${2##*/} uid=pod-uid
        if [[ $path == hydra-rds-bootstrap-tmp ]]; then uid=secret-uid; fi
        jq -e --arg uid "$uid" '.kind == "DeleteOptions" and .preconditions.uid == $uid' >/dev/null || return 1
        echo "$uid" >>actions
        [[ $dbcase != cleanup || $uid != secret-uid ]] ;;
      *) echo unexpected >>actions; return 1 ;;
    esac
  }
  aws() { [[ $dbcase != azure ]] && echo '{"password":"mock-admin-only"}'; }
  export -f kubectl aws tofu
  for dbcase in namespace timeout changed swapped pod secret replacement failed lost cleanup success wrong-image azure; do
    state="$PWD/db-$dbcase"
    mkdir "$state"
    cp ca.pem "$state/ca.pem"
    : >actions
    dbop=("$installer" --context fixture --state-dir "$state")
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
    case $dbcase in
      wrong-image) reason='Expected cloud-fleet-image'; expected='namespace capability' ;;
      namespace) reason='Namespace already exists'; expected='namespace' ;;
      timeout) reason='Default ServiceAccount unavailable'; expected='namespace' ;;
      changed) reason='changed fleet namespace'; expected='namespace' ;;
      swapped) reason='changed fleet namespace'; expected='namespace Pod pod-uid' ;;
      pod) reason='Bootstrap Pod creation unconfirmed'; expected='namespace Pod' ;;
      secret) reason='Bootstrap Secret creation unconfirmed'; expected='namespace Pod Secret pod-uid' ;;
      *) reason='Database bootstrap failed or unconfirmed'; expected='namespace Pod Secret wait secret-uid pod-uid' ;;
    esac
    if [[ $dbcase == azure ]]; then expected="${expected/namespace/namespace capability}"; fi
    if [[ $dbcase != namespace ]]; then expected="${expected/namespace/namespace account}"; fi
    if [[ $dbcase == cleanup ]]; then reason='Unconfirmed bootstrap cleanup'; fi
    if [[ $dbcase == success || $dbcase == azure ]]; then
      "${bootstrap[@]}" >out 2>err || { cat err >&2; exit 1; }
      cmp "$state/database.started" "$state/database.complete"
      for bad in NS_UID=other NS_UID= NS_PHASE=Terminating NS_FAILED=true; do
        refuse 'changed fleet namespace' env "$bad" "${dbop[@]}" install --image "$image" --worker-image "$worker_image" --signing-key signing-key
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
        refuse 'Unconfirmed database bootstrap' "${dbop[@]}" install --image "$image" --worker-image "$worker_image" --signing-key signing-key
      fi
    fi
    if [[ $dbcase != namespace ]]; then refuse 'Existing installation evidence' "${bootstrap[@]}"; fi
    [[ $(paste -sd' ' actions) == "$expected" ]]
  done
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
  for phase in rds-bootstrap install; do
    extra=()
    if [[ $phase == install ]]; then
      cp database.{started,complete} incomplete/
      extra=(--worker-image "$worker_image" --signing-key signing-key)
    fi
    : >context-requests
    CONTEXT_EXIT=0 refuse 'db-password-worker' "$installer" --context fixture --state-dir incomplete "$phase" --image "$image" "${extra[@]}"
    [[ ! -e unexpected-operation && ! -e incomplete/ca.pem && $(wc -l <context-requests) == 1 ]]
  done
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
CONTROL_CASE=grow SOURCES_CASE=old refuse_install "$source_error" \
  --staging-public-key "$pub" --staging-cache-url 'https://cache.example.invalid:443/nix'
for control in empty failed; do
  CONTROL_CASE=$control SOURCES_CASE=old refuse_install 'Expected a working resource metrics API'
done
CONTROL_CASE=ready SOURCES_CASE=old refuse_install "$source_error"
CONTROL_CASE=ready refuse_install 'cannot adopt legacy workloads' --adopt-legacy
for probe in old v1 duplicate lost missing crossed different args extra repeated; do
  SOURCES_CASE=$probe refuse_install "$source_error"
done
echo 'Refused ten unconfirmed or malformed image responses before creating a bootstrap Secret'
refuse_install 'Roster-only staging requires an empty deployment namespace' --stop-after-roster
for probe in legacy duplicate shadowed lost; do
  CAPABILITY=$probe refuse_install 'Fresh installation requires a staged-v1 control image'
done
CAPABILITY=previous refuse_install 'Outstanding fleet writer'
CAPABILITY=partial refuse_install 'Incomplete Pod listing'
CAPABILITY=uncertain refuse_install 'Unconfirmed bootstrap writer'
CAPABILITY=paged refuse_install 'Incomplete deployment listing'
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

# The stamp must come from a strictly earlier Deployment generation, even
# when the duplicated metadata and template labels agree. No write on reapply.
source "$2"
STATE_DIR=$PWD
EXPECTED_UIDS='{"worker-a":"uid-a"}'
WORKERS_JSON='{"items":[{"kind":"Deployment","metadata":{"name":"worker-a"},"spec":{"template":{"metadata":{"labels":{}}}}}]}'
KCTL=(deployment)
deployment() {
  [[ $1 == get || $* == *--dry-run=server* ]] || exit 1
  jq -n --arg stamp "active-$generation" '{metadata:{generation:4,resourceVersion:"42",uid:"uid-a",
    labels:{"hydra.io/activation":$stamp,"hydra.io/scale-revision":"active-3"}},
    spec:{template:{metadata:{labels:{"hydra.io/activation":$stamp}}}}}'
}
generation=3
apply_builders preflight
for generation in 4 5; do
  # Invoke in a new shell so checking the exit status cannot disable errexit
  # inside the preflight pipeline.
  export -f apply_builders deployment
  export generation EXPECTED_UIDS WORKERS_JSON STATE_DIR
  if bash -euo pipefail -c 'KCTL=(deployment); apply_builders preflight' 2>invalid; then exit 1; fi
  grep -q 'Inconsistent Hydra activation labels' invalid
done

# Now drive the packaged commands with three slots on two pools. In one
# pool a node stays up without a Pod. In the other the warm Pod drives the
# autoscaler above min_size. Do not let the fixture contact a real cluster.
tofu -chdir=examples/eks-fleet output -json eks_fleet | jq '
  .zones = ["us-east-2a", "us-east-2b"] | .builder_pools = {
    steady:{id:7,capacity_type:"ON_DEMAND",worker_slots:2,min_nodes:1,max_nodes:2,warm_workers:0},
    burst:{id:3,capacity_type:"SPOT",worker_slots:1,min_nodes:0,max_nodes:1,warm_workers:1}} |
  .worker_capacity = (.builder_pools | map_values({capacity_type,worker_slots,warm_workers,min_size:.min_nodes,max_size:.max_nodes}))' >settings.json
tofu() { cat settings.json; }
kubectl() {
  [[ $1 == --context && $2 == fixture ]] || return 1
  shift 2
  if [[ ${3:-} == exec ]]; then echo exec >>dispatches; fi
  case "$*" in
    'config view '*) echo https://example.invalid ;;
    'get namespace hydra-fleet -o json') namespace ;;
    '-n hydra-fleet get secret hydra-postgres-receiver -o json')
      echo '{"metadata":{"uid":"reader"},"immutable":true,"type":"Opaque","data":{"ca.pem":"YQ==","pg_service.conf":"YQ=="}}' ;;
    '-n hydra-fleet get serviceaccount hydra-cache-reader -o json')
      jq -nc '{kind:"ServiceAccount", metadata:{name:"hydra-cache-reader",namespace:"hydra-fleet"}}'"${ACCOUNT_FILTER:-}" ;;
    '-n hydra-fleet get nodes -l hydra.io/builder -o json')
      jq -n '{items:[("steady", "burst") | {metadata:{labels:{"hydra.io/builder":.}},
        status:{conditions:[{type:"Ready",status:"True"}]}}]}'"${NODE_FILTER:-}" ;;
    '-n hydra-fleet get deployments -o json') cat deployments.json ;;
    '-n hydra-fleet get pods -o json') cat writers.json ;;
    '-n hydra-fleet exec deployment/coordinator -c scheduler -- /bin/hydra-fleet observe-fleet roster')
      jq -c "${SCOPE_FILTER:-.}" scopes
      return "${SCOPE_EXIT:-0}" ;;
    '-n hydra-fleet get deployments,pods -o wide'|'-n hydra-fleet get pods -l hydra.io/autoscale=true '*) ;;
    '-n hydra-fleet delete pod hydra-cache-recover --ignore-not-found') ;;
    '-n hydra-fleet run hydra-cache-recover --rm -i --quiet '*)
      local tid="${FIRST_TRIGGER:-first}" lane
      lane=$(jq -er --arg first "$tid" 'select(.spec.serviceAccountName == "hydra-cache-reader" and
        (.spec.containers[0] | .stdin == true and .stdinOnce == true) and
        ([.spec.volumes[].secret.secretName? | select(.!=null)] == ["hydra-postgres-receiver"])) |
        .spec.containers[0].args |
        if . == ["recover-cache", $first] then "a"
        elif . == ["recover-cache", "second"] then "b"
        else error("Unexpected recovery arguments") end' <<< "${10#--overrides=}") || return 1
      if [[ $lane == b ]]; then tid=second; fi
      jq -e --arg lane "$lane" '.jobset == $lane and .project == "demo" and .directory == "/tmp/recovery" and
        .managedWarmQueue.wireHistory == ("a" * 64) and .receiver == "eks-fleet-receiver" and
        (.trustedPublicKey | startswith("fixture-1:"))' >/dev/null || return 1
      echo "$tid" >> recovered
      cat "issued-$lane"
      if [[ ${LOST_REPLY:-} == "$tid" ]]; then return 1; fi ;;
    '-n hydra-fleet get pods -l app.kubernetes.io/name=gateway -o json')
      jq -n 'def gateway: {metadata:{annotations:{"hydra.io/registration":"registration-v2"}},
                   status:{conditions:[{type:"Ready",status:"True"}]}}; {items:[gateway,gateway]}'"${GATEWAY_FILTER:-}" ;;
    '-n hydra-fleet get pods -l app.kubernetes.io/name=coordinator -o json')
      echo '{"items":[{"metadata":{"name":"leader"},"status":{"conditions":[{"type":"Ready","status":"True"}]}}]}' ;;
    '-n hydra-fleet exec leader -c scheduler -- /bin/timeout --kill-after=2s 30s '*)
      shift 10
      [[ $# == 5 && $1 == /bin/hydra-scheduler-postgres && $2 == inspect-assignment-managed-warm-group &&
         $3 =~ ^/run/hydra/config/lane-([ab])-schedule\.json$ && $5 == --single-selection ]] || return 1
      local lane=${BASH_REMATCH[1]} tid=$4
      # Keep these IDs strings: normal invocation numbers exceed 2^53.
      local row='{"project":"demo","invocation":"100000000000000001","request":"9223372036854775809",
                  "state":"pending","generation":"0","winning":"1000301","occupied":["1301"],"assignments":[
                     {"assignment":0,"operation":"1000301","held":true,"claimant":"1301",
                      "launch":null,"actor":null,"quiet":null}]}'
      if [[ $tid == second ]]; then
        row=$(jq '.assignments[0] += {launch:"claimed",actor:"gone"}' <<< "$row")
      fi
      row=$(jq -ce --arg lane "$lane" --arg tid "$tid" '.jobset=$lane | .trigger=$tid'"${READ_FILTER:-}" <<< "$row") || return 1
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
    '-n hydra-fleet exec leader -c scheduler -- '*)
      if [[ $8 == /bin/hydra-replan-*-v2 && ${OLD_IMAGE:-no} == yes ]]; then
        echo 'old coordinator lacks the safe entrypoint' >&2; return 127
      fi
      echo "${*:8}" >> replans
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
export -f kubectl tofu curl python3 nix
# A protocol-level one-slot group is not a redundant deployment.
cp settings.json multi.json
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
retire=("${op[@]}" replan-unused --lane b --trigger-id first --claimant 1301)
lost=("${op[@]}" replan-lost --lane b --trigger-id second --claimant 1301 --vanished-pod-uid gone)
# Older images must never fall back to the legacy, unguarded scheduler command.
refuse_old() {
  : >replans
  OLD_IMAGE=yes REPLAN_RESPONSE=$replacement refuse 'Unconfirmed replan' "$@"
  grep -q 'old coordinator lacks the safe entrypoint' err
  [[ ! -s replans && ! -s out ]]
}
refuse_old "${retire[@]}" --fallback 1702
REPLAN_RESPONSE=$replacement "${retire[@]}" --fallback 1702 >reply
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
READ_FILTER=' | .occupied=[] | .assignments[0] += {held:false,launch:"retired-claimed",quiet:"whole-action-joined"}' \
  "${op[@]}" inspect-assignment --lane a --trigger-id second | jq -e '
    .state=="pending" and .assignments[0].held==false and .assignments[0].actor=="gone"' >/dev/null
: >replans
"${op[@]}" inspect-assignment --lane b --trigger-id first >snapshot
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
closed=' | .occupied=[] | .assignments[0].held=false'
joined="$closed"' | .assignments[0] += {launch:"retired-claimed",quiet:"whole-action-joined"}'
quiesced=("${op[@]}" replan-quiesced --lane b --trigger-id second --claimant 1301)
if READ_FILTER=$joined REPLAN_RESPONSE=$replacement "${quiesced[@]}" >out 2>err || [[ -s replans ]]; then exit 1; fi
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
if READ_FILTER="$gone" REPLAN_RESPONSE=$replacement "${resume[@]}" --vanished-pod-uid gone >out 2>err || [[ -s replans ]]; then exit 1; fi
if REPLAN_RESPONSE=$replacement "${retire[@]}" --vanished-pod-uid gone >out 2>err || [[ -s replans ]]; then exit 1; fi
refuse_old "${lost[@]}" --fallback 1702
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
refuse_observation ' | .occupied += ["1702"]' "${retire[@]}" --fallback 1702
refuse_observation ' | .occupied += ["1702"]' "${lost[@]}" --fallback 1702
READ_EXIT=1 refuse_observation '' "${lost[@]}"
READ_EXIT=1 refuse_observation '' "${op[@]}" inspect-assignment --lane b --trigger-id first
for frame in duplicate nested multiple oversized absent; do
  READ_FRAME=$frame refuse_observation '' "${retire[@]}"
done
for command in retire lost; do
  : >replans
  if [[ $command == retire ]]; then action=("${retire[@]}"); result=retired-unused
  else action=("${lost[@]}"); result=retired-claimed; fi
  REPLAN_RESPONSE=$result refuse 'Usage:' "${action[@]}" --fallback ''
  REPLAN_RESPONSE=$replacement refuse 'at most one --fallback' "${action[@]}" --fallback 1701 --fallback 1702
  [[ ! -s replans ]]
done
for bad in 'del(.state,.winning)' '.assignments=[null]' '.assignments[0].held=1' '.assignments[0].actor="ghost"'; do
  refuse_observation " | $bad" "${op[@]}" inspect-assignment --lane b --trigger-id first
done
# A previous operation (including a refused proposal) cannot be the
# fallback. A new operation must get the next assignment.
next=' | .assignments = [(.assignments[0] + {operation:"1000701",claimant:"1701",held:false,launch:"retired-unused"}),
        (.assignments[0] + {assignment:1})]'
refuse_observation "$next" "${retire[@]}" --fallback 1701
refuse_observation ' | .assignments += [(.assignments[0] + {operation:"1000702",claimant:"1702",held:false,assignment:null})]' "${retire[@]}" --fallback 1702
# The current grant is valid; a contradictory earlier launch must still
# prevent a second retirement. No unretired or silently released history.
for invalid in '{launch:null}' '{launch:"claimed",actor:"lost"}' \
    '{launch:"retired-claimed",actor:"lost",quiet:null}' \
    '{launch:"retired-claimed",actor:"lost",quiet:"pod-terminated:other"}'; do
  refuse_observation "$next | .assignments[0] += $invalid" "${retire[@]}" --fallback 1702
done
READ_FILTER=$next REPLAN_RESPONSE=$(jq '.assignment=2' <<< "$replacement") "${retire[@]}" --fallback 1702 | jq -e '.assignment==2' >/dev/null
refuse_reply fallback-occupied 'guard refused' "${retire[@]}" --fallback 1702
refuse_reply fallback-unavailable 'guard refused' "${retire[@]}" --fallback 1702
refuse_reply claimed 'raced a claim' "${retire[@]}" --fallback 1702
refuse_reply unrecorded 'No recorded claim' "${lost[@]}" --fallback 1702
refuse_reply retired-claimed 'without replacement' "${lost[@]}" --fallback 1702
refuse_reply retired-unused 'without replacement' "${retire[@]}" --fallback 1702
REPLAN_RESPONSE=retired-claimed "${lost[@]}"
REPLAN_RESPONSE=retired-unused "${retire[@]}"
for bad in '' retired-claimed "$replacement"$'\nclaimed' "${replacement/1702/1701}" "${replacement/1000702/1000701}" \
  "$(jq '.assignment=2' <<< "$replacement")" "$(jq '.assignment=true' <<< "$replacement")" "$(jq '.assignment=0' <<< "$replacement")" \
  '{"claimant":"1701","action":"replanned","claimant":"1702","operation":"1000702","assignment":1}'; do
  refuse_reply "$bad" 'Unconfirmed replan' "${retire[@]}" --fallback 1702
done
refuse_reply "$replacement" 'Unconfirmed replan' "${retire[@]}"
REPLAN_EXIT=1 refuse_reply "$replacement" 'Unconfirmed replan' "${retire[@]}" --fallback 1702
jq -n 'def dep($name;$pool;$claimant;$n):
  {"hydra.io/claimant":$claimant,"hydra.io/worker":$name,"hydra.io/autoscale":"true"} as $labels |
  {metadata:{name:$name,uid:("uid-"+$name),labels:$labels,
     annotations:{"hydra.io/history":("a"*64),"hydra.io/scope":("b"*64)}},
   spec:{replicas:$n,strategy:{type:"Recreate"},selector:{matchLabels:$labels},
     template:{metadata:{labels:$labels},spec:{nodeSelector:{"hydra.io/builder":$pool}}}},status:{readyReplicas:$n}};
  {items:[dep("worker-steady-1";"steady";"1701";0),dep("worker-steady-2";"steady";"1702";0),
          dep("worker-burst-1";"burst";"1301";1)]}' > deployments.json
# Build a complete pooled record for the actual workload renderer. Keep
# the registered histories independent from the placements in the site plan.
fixture_render() (
  # shellcheck source=scripts/deploy-eks-fleet.sh
  source "$installer"
  # shellcheck source=examples/eks-fleet/deploy.sh
  source "$EKS_FILES/deploy.sh"
  export HYDRA_RENDER IMAGE=$image
  HYDRA_RENDER=$(jq -c '.shared_evaluation //= false' settings.json)
  if [[ $1 == intent ]]; then
    roster_request "$PWD/fleet-receipts.json"
    printf '%s\n' "$ROSTER_ID"
  else
    nix_eval 'f.setupAConfig { authorityA = "hydra-journal-v1:${builtins.concatStringsSep "" (builtins.genList (_: "a") 64)}"; }' |
      jq --arg revision "$HYDRA_REVISION" --arg controller "$image" --arg worker "$worker_image" \
        '. + {release:{$revision,$controller,$worker}}'
  fi
)
fixture_render setup > setup.json
jq --arg pub "$pub" --slurpfile cfg settings.json --slurpfile setup setup.json '
  (.receiptA,.receiptB).managedWarmQueue |= (.wireHistory=("a"*64) |
    .rule.placements=$setup[0].rule.placements | .destination.resourceLimits=$setup[0].realizationResourceLimits) |
  .receiptB.managedWarmQueue.evaluator |= (.evaluationOrigin=("5"*64) | .realizationOrigin=("6"*64)) |
  {version:2,bindings:($cfg[0] | {cluster,endpoint,region,writer,cache_bucket,cacheKey:$pub,
     release:$setup[0].release,staging:{key:$pub,url:"",netrc:null,ca:null}}),
   authorities:[.receiptA,.receiptB | .managedWarmQueue.rule.authority],successors:{a:"b",b:"a"},
   sources:{a:{source:"/nix/store/source/a.nix"},b:{source:"/nix/store/source/b.nix"}},
   receipt_a:.receiptA,receipt_b:.receiptB}' "$TEST_RECEIPTS" >fixture-record
fingerprint=$(HYDRA_DRAFT=$(<fixture-record) nix_eval '
  let r = builtins.fromJSON (builtins.getEnv "HYDRA_DRAFT"); in cfg.installationFingerprint {
    receiptA = r.receipt_a; receiptB = r.receipt_b;
  }')
jq --argjson fp "$fingerprint" '.safety_fingerprint=$fp' fixture-record >fleet-receipts.json
witness() {
  local writers lane proof
  writers=$(jq -cn --arg image "$image" 'def writer($l):
    {uid:("original-"+$l),image:$image,args:[("bootstrap-fleet-"+$l+"-v1"),($l*64)]};
    {a:writer("a"),b:writer("b")}')
  for lane in a b; do
    jq -c --arg l "$lane" '.[$l] | del(.uid) + {context:("c"*64)}' <<< "$writers" > "fleet-bootstrap-$lane.started"
  done
  proof=$(bootstrap_proof fleet-receipts.json "$writers")
  jq -cn --argjson writers "$writers" --arg proof "$proof" '{writers:$writers,proof:$proof}' >fleet-bootstrap.complete
  fixture_render intent >fleet-roster.started
  echo original >fleet-roster.uid
  echo '[{"lane":"a","scope":"aa"},{"lane":"b","scope":"bb"}]' >scopes
  printf '%s:%s:original:%s\n' "$(roster_sha <fleet-receipts.json)" "$(<fleet-roster.started)" "$(roster_sha < scopes)" >fleet-roster.complete
}
witness
echo '{"items":[]}' > writers.json
jq '.items | map({key:.metadata.name,value:.metadata.uid}) | from_entries' deployments.json >worker-deployments.json
smoke=("${op[@]}" smoke --url https://example.invalid --signing-key signing-key)
for lane in a b; do
  rm -f submitted
  reason="Gateway not ready: /api/v1/jobsets/demo/$lane/ready"
  UNREADY=$lane refuse "$reason" "${smoke[@]}"
  [[ ! -e submitted ]]
  UNREADY=$lane refuse "$reason" "${op[@]}" status --url https://example.invalid/
done
for gw in ' | .items=[]' ' | del(.items[0].metadata.annotations)' \
          ' | .items[1].metadata.annotations["hydra.io/registration"]="registration-v1"' \
          ' | .items[].status.conditions[0].status="False"' ' | .metadata.continue="more"'; do
  rm -f submitted
  GATEWAY_FILTER=$gw refuse 'Expected ready registration-v2 gateways' "${smoke[@]}"
  [[ ! -e submitted ]]
done
echo "Refused three old coordinator writes and five unconfirmed gateway rollouts"
"${smoke[@]}" >smoke.log
# Real client and profile renderer. Stub the helper, including a lost reply
# after it emitted the complete expected output, and the burst above.
reader=$(<submitted)
for option in empty trailing invalid-first duplicate different-repository; do
  reason='must be an immutable digest'
  case $option in
    empty) args=(--image "") ;;
    trailing) args=(--image "$image" --image "") ;;
    invalid-first) args=(--image not-a-digest --image "$image") ;;
    # Repository punctuation is literal, not a regular expression.
    different-repository) args=(--image "${image/example.invalid/exampleXinvalid}") ;;
    duplicate) args=(--image "$image" --image "$image"); reason='at most one --image' ;;
  esac
  rm -f submitted
  refuse "$reason" "${smoke[@]}" "${args[@]}"
  [[ ! -e submitted ]]
done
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
for pin in missing changed; do
  if [[ $pin == changed ]]; then echo changed >receiver.uid; fi
  refuse_recovery 'Missing or changed immutable recovery'
done
echo reader >receiver.uid
ACCOUNT_FILTER=' | .metadata.annotations["iam.gke.io/gcp-service-account"]="wrong"' refuse_recovery 'changed cache reader identity'
refuse 'original Hydra revision' "${recover_cmd[@]/$image/$worker_image}"
refuse 'Different recovery site or signing key' "${recover_cmd[@]:0:${#recover_cmd[@]}-1}" wrong-key
[[ ! -e recovered ]]
"${recover_cmd[@]}" | jq -e --argjson r "$receipt" '. == $r' >/dev/null
[[ $(<recovered) == first ]]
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
jq -c '.path |= sub("-a$";"-b") |
  .reference |= (fromjson | .key |= sub("5809-0-1$";"5810-0-0") | tojson)' issued-a >issued-b
pair=("${smoke[@]}" --image "$image")
: >recovered
"${pair[@]}" >response
grep -q 'Builds succeeded' response
[[ $(<recovered) == $'first\nsecond' ]]
[[ $(grep -c '"status":"confirmed"' response) == 2 ]]
refuse_pair() {
  : >recovered
  if "${pair[@]}" >response 2>err; then echo "Accepted inconsistent smoke recoveries: $1" >&2; exit 1; fi
  [[ $(<recovered) == $'first\nsecond' ]]
  if grep -Eq 'Builds succeeded|confirmed' response; then exit 1; fi
}
LOST_REPLY=second refuse_pair interrupted
cp issued-b good-second
cp issued-a issued-b
refuse_pair crossed-path
grep -q 'recovered output differs' err
# Even with matching paths a single request cannot have two winners.
jq -c '.path |= sub("-a$";"-b")' issued-a >issued-b
refuse_pair repeated-winner
grep -q 'two distinct managed requests' err
jq -c '.reference |= (fromjson | .key |= sub("5809-0-1$";"5809-0-2") | tojson)' issued-b >other
mv other issued-b
refuse_pair repeated-request
grep -q 'two distinct managed requests' err
mv good-second issued-b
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
cp deployments.json good-workers
cp signing-key real-key
nix --extra-experimental-features nix-command key generate-secret --key-name fixture-1 >different-key
refuse_submission() {
  refuse "$1" "${smoke[@]}"
  [[ ! -e submitted && ! -e recovered ]]
  refuse "$1" "${pair[@]}"
  [[ ! -e submitted && ! -e recovered ]]
}
for bad in '.authorities |= reverse' '.successors.a="a"'; do
  jq "$bad" good-record >fleet-receipts.json
  witness
  refuse_submission 'wrong paired journal bindings'
done
cp good-record fleet-receipts.json
witness
for bad in '.status.conditions[0].status="False"' '.spec.unschedulable=true' '.metadata.deletionTimestamp="now"'; do
  NODE_FILTER=" | .items[0] |= ($bad)" refuse_submission 'Builder nodes'
done
DRIFT=1 refuse_submission 'Live template drift'
SCOPE_FILTER=reverse refuse_submission 'Roster checkpoint|scope'
SCOPE_FILTER='.[1].scope="ef"' refuse_submission 'Roster checkpoint'
SCOPE_EXIT=72 refuse_submission 'Could not observe'
mv fleet-roster.uid withheld
refuse_submission 'missing original roster Pod UID'
echo replacement >fleet-roster.uid
refuse_submission 'mismatched roster witnesses'
mv withheld fleet-roster.uid
jq '.bindings.release.revision=("0"*40)' good-record >fleet-receipts.json
witness
refuse_submission 'original Hydra revision'
cp good-record fleet-receipts.json
witness
echo not-a-key >signing-key
refuse_submission 'error:'
cp different-key signing-key
refuse_submission 'installation or signing key'
cp real-key signing-key
for field in cluster endpoint region writer cache_bucket cacheKey; do
  jq --arg field "$field" '.bindings[$field]="other"' good-record >fleet-receipts.json
  witness
  refuse_submission 'installation or signing key'
done
jq '.receipt_b.managedWarmQueue.evaluator.ledgerHistory=("f"*32)' good-record >fleet-receipts.json
witness
refuse_submission 'fingerprint mismatch'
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
for change in '.uid="replacement"' '.deletionTimestamp="now"' '.annotations["hydra.io/history"]=("d"*64)' \
              '.annotations["hydra.io/scope"]=("e"*64)'; do
  jq ".items[1].metadata |= ($change)" good-workers >deployments.json
  refuse_submission 'differ from saved identities'
done
for change in '.paused=true' '.strategy.type="RollingUpdate"' '.template.metadata.labels["hydra.io/claimant"]="999"' \
              '.selector.matchLabels["hydra.io/worker"]="other"' '.template.spec.nodeSelector["hydra.io/builder"]="other"'; do
  jq ".items[1].spec |= ($change)" good-workers >deployments.json
  refuse_submission 'Mismatched worker Deployment'
done
jq '.metadata.continue="more"' good-workers >deployments.json
refuse_submission 'Incomplete deployment listing'
cp good-workers deployments.json
# Unlike a new submission, historical recovery must not require the
# signer, roster witnesses, live worker identities or new credentials.
rm signing-key fleet-roster.started fleet-roster.complete fleet-roster.uid fleet-bootstrap.complete
mv worker-deployments.json pins
"${recover_cmd[@]}" | jq -e --argjson r "$receipt" '. == $r' >/dev/null
[[ $(<recovered) == first && ! -e submitted ]]
rm recovered
cp real-key signing-key
mv pins worker-deployments.json
# An older receipt can identify an output, never authorize new work.
jq '.version=1' good-record >fleet-receipts.json
refuse_submission 'expected a version 2 installation record'
"${recover_cmd[@]}" | jq -e --argjson r "$receipt" '. == $r' >/dev/null
[[ $(<recovered) == first && ! -e submitted ]]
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
  jq -nc --arg name "$name" --arg image "$image" '{items:[{metadata:{name:$name,uid:"changed"},
    spec:{restartPolicy:"Never",containers:[{name:$name,image:$image,args:["bootstrap-fleet-a-v1",("a"*64)]}]},
    status:{phase:"Succeeded",containerStatuses:[{name:$name,restartCount:0,state:{terminated:{exitCode:0}}}]}}]}' >writers.json
  refuse_submission 'Conflicting bootstrap Pods|Outstanding roster helper|Unconfirmed bootstrap writer'
  jq '.items[0].status.phase="Failed"' writers.json >failed
  mv failed writers.json
  refuse_submission 'Unconfirmed bootstrap writer'
done
echo '{"items":[]}' > writers.json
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
fingerprint=$(HYDRA_DRAFT=$(<shared-draft) nix_eval '
  let r = builtins.fromJSON (builtins.getEnv "HYDRA_DRAFT"); in sharedCfg.installationFingerprint {
    receiptA = r.receipt_a; receiptB = r.receipt_b; inherit (r) authorities;
  }')
jq --argjson fp "$fingerprint" '.safety_fingerprint=$fp' shared-draft >fleet-receipts.json
witness
"${pair[@]}" >response
grep -q 'Builds succeeded' response
[[ $(<recovered) == $'first\nsecond' ]]
rm submitted recovered
jq '.authorities[1] = ("hydra-journal-v1:" + ("c" * 64))' fleet-receipts.json >tampered
mv tampered fleet-receipts.json
witness
refuse_submission 'fingerprint mismatch'
mv paired-settings settings.json
cp good-record fleet-receipts.json
witness

echo 'Packaged recovery: exact path, NAR evidence and receiver; no success on ambiguity, history mismatch or lost reply'
jq '.items[0].spec.replicas = 1 | .items[0].status.readyReplicas = 1' deployments.json >tmp.json
mv tmp.json deployments.json
refuse_submission 'Workers are not at'
jq '.worker_capacity.steady.max_size = 1' settings.json >tmp.json
mv tmp.json settings.json
refuse_submission 'Inconsistent builder capacity'
