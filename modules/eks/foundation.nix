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
    tmp
    mount
    privateSecret
    ;
in
{
  image,
  albVpcCidr ? null,
  includeBuiltInStaging ? true,
  nativeCache ? null,
}:
let
  cacheAccount =
    role:
    res {
      kind = "ServiceAccount";
      name = "hydra-cache-${role}";
      annotations =
        if nativeCache == null then
          null
        else if nativeCache.provider == "azure" then
          {
            "azure.workload.identity/client-id" = nativeCache.${role};
            "azure.workload.identity/tenant-id" = nativeCache.tenant;
          }
        else
          { "iam.gke.io/gcp-service-account" = nativeCache.${role}; };
    };
  stagingKey = mount "staging-key" "/run/hydra-staging" { secret = privateSecret stagingKeySecret; };
in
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
    (cacheAccount "writer")
    (cacheAccount "reader")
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
        volumes = [ tmp.volume ];
        containers = [
          (mkContainer {
            inherit image;
            name = "planner";
            command = [ "/bin/hydra-scheduler-highs" ];
            args = [ "0.0.0.0:${toString plannerPort}" ];
            volumeMounts = [ tmp.mount ];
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
            stagingKey.volume
            tmp.volume
          ];
          containers = [
            (mkContainer {
              inherit image;
              name = "staging";
              args = [ "staging-cache" ];
              volumeMounts = daemon.mounts ++ [
                stagingKey.mount
                tmp.mount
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
