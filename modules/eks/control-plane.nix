{
  cfg,
  constructors,
  networking,
  privatePostgres,
}:
let
  inherit (cfg)
    namespace
    coordinatorName
    gatewayName
    scalerName
    pgSecretControl
    pgSecretWorker
    pgDir
    ;
  inherit (constructors)
    k8sList
    labels
    mkCm
    mkDep
    mkPod
    mkContainer
    mkPdb
    ;
in
{
  image,
  receiptA,
  receiptB,
  authorities ? null,
  sources,
  deploymentUids,
  warmWorkers ? cfg.baseline,
  hostname ? null,
  certificateArn ? null,
  albVpcCidr ? null,
}:
let
  configs = cfg.fleetConfigs {
    inherit
      receiptA
      receiptB
      authorities
      sources
      ;
  };
  leanEnv = [
    {
      name = "LEAN_NUM_THREADS";
      value = "2";
    }
    {
      name = "HOME";
      value = "/tmp";
    }
  ];
  dbPod =
    secretName: spec:
    mkPod (
      spec
      // {
        nonRoot = true;
        volumes = spec.volumes ++ [
          {
            name = "postgres";
            secret = {
              inherit secretName;
              defaultMode = 288;
            };
          }
          privatePostgres.volume
        ];
        extra = (spec.extra or { }) // {
          initContainers = [ (privatePostgres.init // { inherit image; }) ];
        };
      }
    );
  pgMount = {
    name = privatePostgres.volume.name;
    mountPath = pgDir;
    readOnly = true;
  };
  stdMounts = [
    {
      name = "config";
      mountPath = "/run/hydra/config";
      readOnly = true;
    }
    pgMount
    {
      name = "tmp";
      mountPath = "/tmp";
    }
  ];
  scalerCm = mkCm {
    name = scalerName;
    data = {
      "scaler.json" = cfg.scalerConfig { inherit receiptA deploymentUids warmWorkers; };
      kubeconfig = {
        apiVersion = "v1";
        kind = "Config";
        current-context = "hydra";
        clusters = [
          {
            name = "local";
            cluster = {
              server = "https://kubernetes.default.svc";
              certificate-authority = "/run/hydra/scaler/ca.crt";
            };
          }
        ];
        contexts = [
          {
            name = "hydra";
            context = {
              cluster = "local";
              user = "scaler";
              inherit namespace;
            };
          }
        ];
        users = [
          {
            name = "scaler";
            user.tokenFile = "/run/hydra/scaler/token";
          }
        ];
      };
    };
  };
  coordCm = mkCm {
    name = coordinatorName;
    data = {
      inherit (configs)
        "shared-schedule.json"
        "lane-a-schedule.json"
        "lane-b-schedule.json"
        "reconcile-a.json"
        "reconcile-b.json"
        ;
    };
  };
  gwCm = mkCm {
    name = gatewayName;
    data."gateway.json" = configs."gateway.json";
  };
  coordRole =
    name: command: args:
    mkContainer {
      inherit
        image
        name
        command
        args
        ;
      volumeMounts = stdMounts;
      nonRoot = true;
      extra.env = leanEnv;
    };
in
k8sList (
  [
    scalerCm.object
    (mkDep {
      name = scalerName;
      replicas = 2;
      rolling = true;
      pod = dbPod pgSecretWorker {
        spreadLabel = labels scalerName;
        extra.serviceAccountName = "hydra-scaler";
        volumes = [
          {
            name = "scaler";
            projected = {
              defaultMode = 288;
              sources = [
                { configMap.name = scalerCm.name; }
                {
                  configMap = {
                    name = "kube-root-ca.crt";
                    items = [
                      {
                        key = "ca.crt";
                        path = "ca.crt";
                      }
                    ];
                  };
                }
                {
                  serviceAccountToken = {
                    path = "token";
                    expirationSeconds = 3600;
                  };
                }
              ];
            };
          }
          {
            name = "tmp";
            emptyDir = { };
          }
        ];
        containers = [
          (mkContainer {
            inherit image;
            name = "scaler";
            command = [ "/bin/hydra-managed-warm-scaler-postgres" ];
            args = [ "/run/hydra/scaler/scaler.json" ];
            nonRoot = true;
            extra.env = leanEnv;
            volumeMounts = [
              {
                name = "scaler";
                mountPath = "/run/hydra/scaler";
                readOnly = true;
              }
              pgMount
              {
                name = "tmp";
                mountPath = "/tmp";
              }
            ];
          })
        ];
      };
    })
    (mkPdb scalerName)

    coordCm.object
    (mkDep {
      name = coordinatorName;
      replicas = 2;
      rolling = true;
      pod = dbPod pgSecretControl {
        spreadLabel = labels coordinatorName;
        volumes = [
          {
            name = "config";
            configMap.name = coordCm.name;
          }
          {
            name = "tmp";
            emptyDir = { };
          }
        ];
        containers = [
          (coordRole "scheduler"
            [ "/bin/hydra-scheduler-postgres" ]
            [ "schedule-managed-warm-shared-group" "/run/hydra/config/shared-schedule.json" ]
          )
          (coordRole "observer"
            [ "/bin/hydra-scheduler-postgres" ]
            [ "advertise-managed-warm-group" "/run/hydra/config/lane-a-schedule.json" ]
          )
          (coordRole "reconciler-a"
            [ "/bin/hydra-evaluation-reconciler-postgres" ]
            [ "--poll-roster" "/run/hydra/config/reconcile-a.json" ]
          )
          (coordRole "reconciler-b"
            [ "/bin/hydra-evaluation-reconciler-postgres" ]
            [ "--poll-roster" "/run/hydra/config/reconcile-b.json" ]
          )
        ];
      };
    })
    (mkPdb coordinatorName)

    gwCm.object
    (mkDep {
      name = gatewayName;
      podAnnotations."hydra.io/registration" = "registration-v2";
      replicas = 2;
      rolling = true;
      pod = dbPod pgSecretControl {
        spreadLabel = labels gatewayName;
        volumes = [
          {
            name = "config";
            configMap.name = gwCm.name;
          }
          {
            name = "tmp";
            emptyDir = { };
          }
        ];
        containers = [
          (mkContainer {
            inherit image;
            name = "gateway";
            command = [ "/bin/hydra-web-gateway" ];
            args = [
              "/run/hydra/config/gateway.json"
              "8089"
            ];
            volumeMounts = stdMounts;
            cpu = "500m";
            memory = "512Mi";
            nonRoot = true;
            extra = {
              env = leanEnv;
              readinessProbe = {
                exec.command = [
                  "/bin/curl"
                  "--fail"
                  "--silent"
                  "--max-time"
                  "4"
                  "http://127.0.0.1:8089/api/v1/ready"
                ];
                periodSeconds = 3;
                timeoutSeconds = 5;
              };
            };
          })
          (mkContainer {
            inherit image;
            name = "proxy";
            command = [ "/bin/socat" ];
            args = [
              "TCP4-LISTEN:8080,bind=0.0.0.0,reuseaddr,fork"
              "TCP4:127.0.0.1:8089"
            ];
            volumeMounts = [
              {
                name = "tmp";
                mountPath = "/tmp";
              }
            ];
            cpu = "100m";
            memory = "128Mi";
            nonRoot = true;
            extra = {
              ports = [
                {
                  name = "http";
                  containerPort = 8080;
                }
              ];
              readinessProbe = {
                httpGet = {
                  path = "/api/v1/ready";
                  port = 8080;
                };
                periodSeconds = 3;
              };
            };
          })
        ];
      };
    })
    (mkPdb gatewayName)
  ]
  ++ networking.ingress { inherit hostname certificateArn albVpcCidr; }
)
