{
  lib,
  groupedPostgres,
  groupedKubernetes,
  builderPools ? null,
  sharedEvaluation ? false,
  installer ? false,
  portable ? false,
  workload ? null,
}:
let
  cfg = import ./config.nix {
    inherit
      lib
      groupedPostgres
      builderPools
      sharedEvaluation
      installer
      workload
      ;
  };
  app = import groupedKubernetes;
  cacheGateway = args: import ../../modules/eks/cloud-cache.nix (args // { inherit lib; });
  accountAnnotations =
    cache: role:
    if cache == null then
      null
    else if cache.provider == "azure" then
      {
        "azure.workload.identity/client-id" = cache.${role};
        "azure.workload.identity/tenant-id" = cache.tenant;
      }
    else
      {
        "iam.gke.io/gcp-service-account" = cache.${role};
        "iam.gke.io/return-principal-id-as-email" = "true";
      };
  inherit (cfg) gatewayName;
  inherit
    (app.constructors {
      inherit lib;
      inherit (cfg) namespace;
    })
    res
    ;
in
cfg
// (app.mkWorkloads {
  inherit
    lib
    cfg
    portable
    cacheGateway
    accountAnnotations
    ;
  pooled = builderPools != null;
  spotTolerations =
    cache: pool:
    lib.optional
      (
        cache != null && cache.provider == "azure" && (builderPools.${pool}.capacity_type or null) == "SPOT"
      )
      {
        key = "kubernetes.azure.com/scalesetpriority";
        operator = "Equal";
        value = "spot";
        effect = "NoSchedule";
      };
  ingress =
    {
      hostname,
      certificateArn,
      albVpcCidr,
    }:
    lib.optional (hostname != null && certificateArn != null) (res {
      apiVersion = "networking.k8s.io/v1";
      kind = "Ingress";
      name = gatewayName;
      annotations = {
        "alb.ingress.kubernetes.io/scheme" = "internal";
        "alb.ingress.kubernetes.io/target-type" = "ip";
        "alb.ingress.kubernetes.io/listen-ports" = ''[{"HTTPS":443}]'';
        "alb.ingress.kubernetes.io/ssl-policy" = "ELBSecurityPolicy-TLS13-1-2-2021-06";
        "alb.ingress.kubernetes.io/certificate-arn" = certificateArn;
        "alb.ingress.kubernetes.io/healthcheck-path" = "/api/v1/ready";
        "alb.ingress.kubernetes.io/success-codes" = "200";
        "alb.ingress.kubernetes.io/load-balancer-attributes" =
          "routing.http.drop_invalid_header_fields.enabled=true";
      }
      // lib.optionalAttrs (albVpcCidr != null) {
        "alb.ingress.kubernetes.io/inbound-cidrs" = albVpcCidr;
      };
      extra.spec = {
        ingressClassName = "alb";
        rules = [
          {
            host = hostname;
            http.paths = [
              {
                path = "/api/v1/";
                pathType = "Prefix";
                backend.service = {
                  name = gatewayName;
                  port.number = 8080;
                };
              }
            ];
          }
        ];
      };
    });
})
// {
  cacheReader =
    { cache, image }:
    cacheGateway {
      inherit cache image;
      reader = true;
    };
}
// lib.optionalAttrs installer {
  readerAnnotations = cache: if cache == null then { } else accountAnnotations cache "reader";
}
