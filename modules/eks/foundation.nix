{
  lib,
  cfg,
  constructors,
  networking,
  daemon,
}:
let
  inherit (cfg)
    namespace
    workerNames
    plannerName
    plannerPort
    stagingName
    stagingPort
    stagingKeySecret
    ;
  inherit (constructors)
    k8sList
    labels
    res
    mkDep
    mkPod
    mkContainer
    mkPdb
    ;
in
{
  image,
  albVpcCidr ? null,
  includeBuiltInStaging ? true,
}:
k8sList (
  [
    (res {
      kind = "Namespace";
      name = namespace;
      namespaced = false;
    })
    (res {
      kind = "ServiceAccount";
      name = "hydra-scaler";
    })
    (res {
      kind = "ServiceAccount";
      name = "hydra-cache-writer";
    })
    (res {
      kind = "ServiceAccount";
      name = "hydra-cache-reader";
    })
    (res {
      apiVersion = "rbac.authorization.k8s.io/v1";
      kind = "Role";
      name = "hydra-scaler";
      extra.rules = [
        {
          apiGroups = [ "apps" ];
          resources = [ "deployments" ];
          resourceNames = workerNames;
          verbs = [
            "get"
            "patch"
          ];
        }
        {
          apiGroups = [ "apps" ];
          resources = [ "replicasets" ];
          verbs = [ "list" ];
        }
        {
          apiGroups = [ "" ];
          resources = [ "pods" ];
          verbs = [ "list" ];
        }
      ];
    })
    (res {
      apiVersion = "rbac.authorization.k8s.io/v1";
      kind = "RoleBinding";
      name = "hydra-scaler";
      extra = {
        subjects = [
          {
            kind = "ServiceAccount";
            name = "hydra-scaler";
            inherit namespace;
          }
        ];
        roleRef = {
          apiGroup = "rbac.authorization.k8s.io";
          kind = "Role";
          name = "hydra-scaler";
        };
      };
    })
  ]
  ++ networking.core albVpcCidr
  ++ [
    (mkDep {
      name = plannerName;
      replicas = 2;
      rolling = true;
      pod = mkPod {
        nonRoot = true;
        spreadLabel = labels plannerName;
        volumes = [
          {
            name = "tmp";
            emptyDir = { };
          }
        ];
        containers = [
          (mkContainer {
            inherit image;
            name = "planner";
            command = [ "/bin/hydra-scheduler-highs" ];
            args = [ "0.0.0.0:${toString plannerPort}" ];
            volumeMounts = [
              {
                name = "tmp";
                mountPath = "/tmp";
              }
            ];
            nonRoot = true;
            extra.readinessProbe.grpc.port = plannerPort;
          })
        ];
      };
    })
    (mkPdb plannerName)
  ]
  ++ lib.optionals includeBuiltInStaging (
    networking.staging
    ++ [
      (mkDep {
        name = stagingName;
        replicas = 2;
        rolling = true;
        pod = mkPod {
          spreadLabel = labels stagingName;
          volumes = daemon.volumes ++ [
            {
              name = "staging-key";
              secret = {
                secretName = stagingKeySecret;
                defaultMode = 256;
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
              name = "staging";
              args = [ "staging-cache" ];
              volumeMounts = daemon.mounts ++ [
                {
                  name = "staging-key";
                  mountPath = "/run/hydra-staging";
                  readOnly = true;
                }
                {
                  name = "tmp";
                  mountPath = "/tmp";
                }
              ];
              extra.readinessProbe.httpGet = {
                path = "/nix-cache-info";
                port = stagingPort;
              };
            })
          ];
        };
      })
      (mkPdb stagingName)
    ]
  )
  ++ networking.evaluators
  ++ networking.builders
)
