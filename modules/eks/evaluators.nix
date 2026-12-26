{
  lib,
  cfg,
  constructors,
  daemon,
}:
let
  inherit (cfg)
    evaluatorNames
    evaluatorServices
    pgSecretEvalA
    pgSecretEvalB
    pgDir
    evalPort
    ;
  inherit (constructors)
    k8sList
    labels
    mkCm
    mkDep
    mkPod
    mkContainer
    ;
in
{
  image,
  authorities,
  sources,
  zones,
}:
k8sList (
  lib.concatLists (
    lib.imap0 (
      i: name:
      let
        peer = builtins.elemAt evaluatorNames (1 - i);
        zone = builtins.elemAt zones i;
        cm = mkCm {
          inherit name;
          data."evaluator.json" = cfg.evaluatorConfig {
            journalService = builtins.elemAt evaluatorServices i;
            inherit sources;
            authority = builtins.elemAt authorities i;
          };
        };
        prepMounts = daemon.mounts ++ [
          {
            name = "tmp";
            mountPath = "/tmp";
          }
        ];
      in
      [
        cm.object
        (mkDep {
          inherit name;
          replicas = 1;
          pod = mkPod {
            volumes = daemon.volumes ++ [
              {
                name = "config";
                configMap.name = cm.name;
              }
              {
                name = "postgres";
                secret = {
                  secretName = if i == 0 then pgSecretEvalA else pgSecretEvalB;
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
                name = "evaluator";
                args = [ "evaluator" ];
                cpu = "500m";
                memory = "1Gi";
                volumeMounts = prepMounts ++ [
                  {
                    name = "config";
                    mountPath = "/run/hydra/evaluator";
                    readOnly = true;
                  }
                  {
                    name = "postgres";
                    mountPath = pgDir;
                    readOnly = true;
                  }
                ];
                extra = {
                  readinessProbe.grpc.port = evalPort;
                  env = [
                    {
                      name = "IETS_CACHE";
                      value = "false";
                    }
                    {
                      name = "HYDRA_EVALUATOR_CONFIG";
                      value = "/run/hydra/evaluator/evaluator.json";
                    }
                  ];
                };
              })
            ];
            extra = {
              initContainers = [
                (mkContainer {
                  inherit image;
                  name = "prepare";
                  args = [ "prepare-store" ];
                  volumeMounts = prepMounts;
                })
              ];
              affinity = {
                nodeAffinity.preferredDuringSchedulingIgnoredDuringExecution = [
                  {
                    weight = 100;
                    preference.matchExpressions = [
                      {
                        key = "topology.kubernetes.io/zone";
                        operator = "In";
                        values = [ zone ];
                      }
                    ];
                  }
                ];
                podAntiAffinity.preferredDuringSchedulingIgnoredDuringExecution = [
                  {
                    weight = 100;
                    podAffinityTerm = {
                      topologyKey = "topology.kubernetes.io/zone";
                      labelSelector.matchLabels = labels peer;
                    };
                  }
                ];
              };
            };
          };
        })
      ]
    ) evaluatorNames
  )
)
