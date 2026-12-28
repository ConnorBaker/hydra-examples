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
    mount
    privateSecret
    tmp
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
        config = mount "config" "/run/hydra/evaluator" { configMap.name = cm.name; };
        postgres = mount "postgres" pgDir {
          secret = privateSecret (if i == 0 then pgSecretEvalA else pgSecretEvalB);
        };
        prepMounts = daemon.mounts ++ [ tmp.mount ];
      in
      [
        cm.object
        (mkDep {
          inherit name;
          replicas = 1;
          pod = mkPod {
            volumes = daemon.volumes ++ [
              config.volume
              postgres.volume
              tmp.volume
            ];
            containers = [
              (mkContainer {
                inherit image;
                name = "evaluator";
                args = [ "evaluator" ];
                cpu = "500m";
                memory = "1Gi";
                volumeMounts = prepMounts ++ [
                  config.mount
                  postgres.mount
                ];
                extra = {
                  # Withdraw a broken listener, not a potentially active producer.
                  # The generic gRPC health check cannot observe the Pod-local store.
                  readinessProbe =
                    if daemon.portable then
                      {
                        exec.command = [
                          "/bin/sh"
                          "-ec"
                          "/bin/nix --store daemon store info >/dev/null && exec /bin/grpc-health-probe -addr=127.0.0.1:${toString evalPort}"
                        ];
                        failureThreshold = 1;
                        timeoutSeconds = 5;
                      }
                    else
                      { grpc.port = evalPort; };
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
              initContainers = lib.optional (!daemon.portable) (mkContainer {
                inherit image;
                name = "prepare";
                args = [ "prepare-store" ];
                volumeMounts = prepMounts;
              });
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
