# Foundation applies each Service with its policy, in fleet order. The
# optional ALB Ingress is applied later, with the control plane.
{
  lib,
  cfg,
  constructors,
}:
let
  inherit (cfg)
    plannerName
    gatewayName
    coordinatorName
    stagingName
    evalPort
    workerPort
    plannerPort
    stagingPort
    slots
    workerNames
    evaluatorNames
    ;
  inherit (constructors)
    labels
    workerSel
    res
    mkSvc
    mkNetPol
    podRule
    ;
  workerSelector = name: workerSel name slots.${name}.claimant;
in
{
  core =
    albVpcCidr:
    let
      gwRules = [
        (podRule [ { "hydra.io/submitter" = "true"; } ] [ 8080 ])
      ]
      ++ lib.optional (albVpcCidr != null) {
        from = [ { ipBlock.cidr = albVpcCidr; } ];
        ports = [
          {
            protocol = "TCP";
            port = 8080;
          }
        ];
      };
    in
    [
      (mkNetPol "default-deny" { } [ ])
      (mkSvc {
        name = plannerName;
        ports.grpc = plannerPort;
        h2c = true;
      })
      (mkNetPol plannerName (labels plannerName) [
        (podRule [ (labels coordinatorName) ] [ plannerPort ])
      ])
      (mkSvc {
        name = gatewayName;
        ports.http = 8080;
      })
      (mkNetPol gatewayName (labels gatewayName) gwRules)
    ];

  staging = [
    (mkSvc {
      name = stagingName;
      ports.http = stagingPort;
    })
    (mkNetPol stagingName (labels stagingName) [
      (podRule (map workerSelector workerNames) [ stagingPort ])
    ])
  ];

  evaluators = lib.concatMap (name: [
    (mkSvc {
      inherit name;
      ports.grpc = evalPort;
      h2c = true;
    })
    (mkNetPol name (labels name) [
      (podRule [ (labels gatewayName) (labels coordinatorName) ] [ evalPort ])
    ])
  ]) evaluatorNames;

  builders = lib.concatMap (
    name:
    let
      sel = workerSelector name;
    in
    [
      (mkSvc {
        inherit name;
        ports.grpc = workerPort;
        selector = sel;
        h2c = true;
      })
      (mkNetPol name sel [ (podRule [ (labels coordinatorName) ] [ workerPort ]) ])
    ]
  ) workerNames;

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
}
