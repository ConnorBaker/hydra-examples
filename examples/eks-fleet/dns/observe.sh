# shellcheck shell=bash
# Read the expected eks_fleet output on stdin. Emit just the DNS inputs, and
# only after the live observation and the context/state rechecks succeed.
set -euo pipefail
[[ ( $# == 1 || $# == 2 && -n $2 ) && -n $1 ]] || { echo 'Expected a Kubernetes context and optional OpenTofu root.' >&2; exit 2; }
k=(kubectl --context "$1")

fleet_inputs() {
  jq -cse '
    if length != 1 then error("Expected one eks_fleet output") else .[0] end |
    {cluster, endpoint, region, vpc_id, vpc_cidr, alb_role_arn, hostname, certificate_arn, route53_zone_id} |
    if all(.[]; type == "string" and length > 0) then .
    else error("Ingress disabled or incomplete fleet identity") end'
}
fleet=$(fleet_inputs)
endpoint=$(jq -er .endpoint <<< "$fleet")
check_context() {
  local server
  server=$("${k[@]}" config view --minify -o jsonpath='{.clusters[0].cluster.server}')
  [[ $endpoint =~ ^https://[a-zA-Z0-9.-]+(:443)?$ &&
     ( $server == "${endpoint%:443}" || $server == "${endpoint%:443}:443" ) ]] || { echo 'Wrong EKS endpoint for DNS observation.' >&2; exit 1; }
}
check_context
"${k[@]}" -n hydra-fleet wait --timeout=5m --for=jsonpath='{.status.loadBalancer.ingress[0].hostname}' ingress/gateway >/dev/null
binding=$("${k[@]}" -n hydra-fleet get ingress gateway -o json | jq -cse --argjson fleet "$fleet" '
  if length != 1 then error("Expected one Ingress") else .[0] end |
  # Match the rendered ALB contract, including omitted controller overrides
  # (e.g. security-groups would bypass inbound-cidrs). Ignore kubectl metadata.
  (.metadata.annotations | with_entries(select(.key | startswith("alb.ingress.kubernetes.io/")))) as $alb |
  .status.loadBalancer.ingress as $targets |
  if .apiVersion == "networking.k8s.io/v1" and .kind == "Ingress" and
     .metadata.namespace == "hydra-fleet" and .metadata.name == "gateway" and
     .metadata.deletionTimestamp == null and (.metadata.uid | type == "string" and length > 0) and
     .metadata.annotations["kubernetes.io/ingress.class"] == null and
     $alb == {
       "alb.ingress.kubernetes.io/scheme":"internal",
       "alb.ingress.kubernetes.io/target-type":"ip",
       "alb.ingress.kubernetes.io/listen-ports":"[{\"HTTPS\":443}]",
       "alb.ingress.kubernetes.io/ssl-policy":"ELBSecurityPolicy-TLS13-1-2-2021-06",
       "alb.ingress.kubernetes.io/certificate-arn":$fleet.certificate_arn,
       "alb.ingress.kubernetes.io/healthcheck-path":"/api/v1/ready",
       "alb.ingress.kubernetes.io/success-codes":"200",
       "alb.ingress.kubernetes.io/load-balancer-attributes":"routing.http.drop_invalid_header_fields.enabled=true",
       "alb.ingress.kubernetes.io/inbound-cidrs":$fleet.vpc_cidr
     } and
     .spec == {ingressClassName:"alb",rules:[{host:$fleet.hostname,http:{paths:[{
       path:"/api/v1/",pathType:"Prefix",backend:{service:{name:"gateway",port:{number:8080}}}
     }]}}]} and
     ($targets | type == "array" and length == 1) and
     $targets[0].ip == null and ($targets[0].hostname | type == "string" and test("^[A-Za-z0-9-]+([.][A-Za-z0-9-]+)+\\z"))
  then {fleet:$fleet, ingress:{uid:.metadata.uid, dns_name:$targets[0].hostname}}
  else error("Expected the internal gateway Ingress with one ALB hostname") end')
check_context
current=$(tofu -chdir="${2-examples/eks-fleet}" output -json eks_fleet | fleet_inputs)
[[ $current == "$fleet" ]] || { echo 'Fleet DNS inputs changed. Recheck the infrastructure state.' >&2; exit 1; }
printf '%s\n' "$binding"
