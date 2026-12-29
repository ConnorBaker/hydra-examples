# Optional overlay for the grouped gateway, after installation and release.
{
  lib,
  groupedKubernetes,
  provider,
  image,
  hostname,
  clientCidr,
}:
let
  k = (import groupedKubernetes).constructors {
    inherit lib;
    namespace = "hydra-fleet";
  };
  name = "gateway-tls";
  selector = k.labels name;
  octet = "(0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])";
  private = "(10[.]${octet}|172[.](1[6-9]|2[0-9]|3[01])|192[.]168)([.]${octet}){2}";
  # Reject masks extending beyond the private range (e.g. 172.16.0.0/8).
  prefix =
    if lib.hasPrefix "10." clientCidr then
      8
    else if lib.hasPrefix "172." clientCidr then
      12
    else
      16;
  label = "[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?";
  config = k.mkCm {
    inherit name;
    data."nginx.conf" = builtins.replaceStrings [ "@hostname@" ] [ hostname ] (
      builtins.readFile ./cloud-ingress.conf
    );
  };
  mounts = [
    (k.mount "config" "/config" { configMap.name = config.name; })
    (k.mount "tls" "/tls" {
      secret = {
        secretName = name;
        defaultMode = 288; # 0440; fsGroup 1000
      };
    })
    k.tmp
  ];
  container = k.mkContainer {
    inherit name image;
    command = [ "/bin/nginx" ];
    args = [
      "-e"
      "stderr"
      "-c"
      "/config/nginx.conf"
    ];
    nonRoot = true;
    volumeMounts = map (m: m.mount) mounts;
    extra.readinessProbe = {
      periodSeconds = 5;
      timeoutSeconds = 4;
      httpGet = {
        scheme = "HTTPS";
        port = 8443;
        path = "/api/v1/ready";
        httpHeaders = [
          {
            name = "Host";
            value = hostname;
          }
        ];
      };
    };
  };
in
assert provider == "azure" || provider == "gcp";
assert builtins.match "[a-z0-9.-]+(:[0-9]+)?/[a-z0-9._/-]+@sha256:[0-9a-f]{64}" image != null;
assert
  builtins.match "${label}([.]${label})+" hostname != null && builtins.stringLength hostname <= 253;
assert
  builtins.match "${private}/(8|9|[12][0-9]|3[0-2])" clientCidr != null
  && lib.toInt (lib.last (lib.splitString "/" clientCidr)) >= prefix;
k.k8sList [
  config.object
  (k.mkNetPol name selector [
    {
      from = [ { ipBlock.cidr = clientCidr; } ];
      ports = [
        {
          protocol = "TCP";
          port = 8443;
        }
      ];
    }
  ])
  (k.mkPdb name)
  (k.mkDep {
    inherit name;
    selector = selector // {
      "hydra.io/submitter" = "true";
    };
    replicas = 2;
    rolling = true;
    pod = k.mkPod {
      containers = [ container ];
      volumes = map (m: m.volume) mounts;
      nonRoot = true;
      spreadLabel = selector;
    };
  })
  (k.res {
    inherit name;
    kind = "Service";
    annotations =
      if provider == "azure" then
        {
          "service.beta.kubernetes.io/azure-load-balancer-internal" = "true";
        }
      else
        {
          "networking.gke.io/load-balancer-type" = "Internal";
        };
    extra.spec = {
      inherit selector;
      type = "LoadBalancer";
      ipFamilies = [ "IPv4" ];
      externalTrafficPolicy = "Local";
      loadBalancerSourceRanges = [ clientCidr ];
      ports = [
        {
          name = "https";
          protocol = "TCP";
          port = 443;
          targetPort = 8443;
        }
      ];
    };
  })
]
