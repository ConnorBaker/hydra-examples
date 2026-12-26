{
  lib,
  cfg,
  constructors,
  pooled,
}:
let
  inherit (cfg)
    slots
    workerNames
    pgSecretWorker
    pgDir
    cacheKeySecret
    workerPort
    ;
  inherit (constructors)
    k8sList
    workerSel
    mkCm
    mkDep
    mkPod
    ;
in
{
  workerImage,
  receiptA,
  cacheBucket,
  region,
  warmWorkers ? cfg.baseline,
  advertisedDerivationCaches ? null,
  trustedPublicKeys ? [ ],
  inputCacheSecret ? null,
  inputCacheCaSecret ? null,
  cacheEndpoint ? null,
  compression ? null,
  cacheCredentialsSecret ? null,
}:
assert lib.assertMsg (cfg.validWarm warmWorkers) "Invalid warm baseline";
let
  qa = receiptA.managedWarmQueue;
in
k8sList (
  lib.concatLists (
    map (
      name:
      let
        inherit (slots.${name}) claimant;
        sel = workerSel name claimant;
        cm = mkCm {
          inherit name;
          data."worker.json" = cfg.workerConfig {
            inherit
              receiptA
              claimant
              cacheBucket
              region
              advertisedDerivationCaches
              cacheEndpoint
              compression
              ;
          };
        };
        nixLines = [
          "substitute = false"
          "substituters ="
          "require-sigs = true"
          "narinfo-cache-negative-ttl = 0"
          "narinfo-cache-positive-ttl = 0"
        ]
        ++ lib.optional (trustedPublicKeys != [ ]) (
          "trusted-public-keys = " + lib.concatStringsSep " " trustedPublicKeys
        )
        ++ lib.optional (inputCacheSecret != null) "netrc-file = /run/hydra/input-cache/netrc"
        ++ lib.optional (inputCacheCaSecret != null) "ssl-cert-file = /run/hydra/input-cache-ca/ca.crt";
      in
      [
        cm.object
        (mkDep {
          inherit name;
          selector = sel;
          replicas = if builtins.elem name warmWorkers then 1 else 0;
          podAnnotations."cluster-autoscaler.kubernetes.io/safe-to-evict" = "false";
          resLabels = sel;
          resAnnotations = {
            "hydra.io/history" = qa.wireHistory;
            "hydra.io/scope" = qa.scope;
          };
          pod = mkPod {
            seccomp = false;
            volumes = [
              {
                name = "worker";
                configMap.name = cm.name;
              }
              {
                name = "postgres";
                secret = {
                  secretName = pgSecretWorker;
                  defaultMode = 256;
                };
              }
              {
                name = "cache-key";
                secret = {
                  secretName = cacheKeySecret;
                  defaultMode = 256;
                };
              }
              {
                name = "execution";
                emptyDir = { };
              }
            ]
            ++ lib.optional (inputCacheSecret != null) {
              name = "input-cache";
              secret = {
                secretName = inputCacheSecret;
                defaultMode = 256;
                items = [
                  {
                    key = "netrc";
                    path = "netrc";
                  }
                ];
              };
            }
            ++ lib.optional (inputCacheCaSecret != null) {
              name = "input-cache-ca";
              secret = {
                secretName = inputCacheCaSecret;
                items = [
                  {
                    key = "ca.crt";
                    path = "ca.crt";
                  }
                ];
              };
            }
            ++ lib.optional (cacheCredentialsSecret != null) {
              name = "s3-credentials";
              secret = {
                secretName = cacheCredentialsSecret;
                defaultMode = 256;
                items = [
                  {
                    key = "credentials";
                    path = "credentials";
                  }
                ];
              };
            };
            containers = [
              {
                name = "worker";
                image = workerImage;
                command = [
                  "/bin/sh"
                  "-ec"
                  "chmod 0700 /execution && exec /bin/hydra-managed-warm-worker-postgres-pod /run/hydra/worker/worker.json"
                ];
                securityContext = {
                  privileged = true;
                  runAsUser = 0;
                };
                ports = [
                  {
                    name = "grpc";
                    containerPort = workerPort;
                  }
                ];
                readinessProbe = {
                  grpc.port = workerPort;
                  periodSeconds = 2;
                };
                resources.requests = {
                  cpu = "500m";
                  memory = "1Gi";
                };
                env = [
                  {
                    name = "HYDRA_WORKER_INSTANCE";
                    valueFrom.fieldRef = {
                      apiVersion = "v1";
                      fieldPath = "metadata.uid";
                    };
                  }
                  {
                    name = "AWS_CA_BUNDLE";
                    value = "/etc/ssl/certs/ca-bundle.crt";
                  }
                ]
                ++ lib.optional (advertisedDerivationCaches != null) {
                  name = "NIX_CONFIG";
                  value = lib.concatStringsSep "\n" nixLines + "\n";
                }
                ++ lib.optionals (cacheCredentialsSecret != null) [
                  {
                    name = "AWS_SHARED_CREDENTIALS_FILE";
                    value = "/run/hydra/s3-credentials/credentials";
                  }
                  {
                    name = "AWS_CONFIG_FILE";
                    value = "/dev/null";
                  }
                  {
                    name = "AWS_EC2_METADATA_DISABLED";
                    value = "true";
                  }
                ];
                volumeMounts = [
                  {
                    name = "worker";
                    mountPath = "/run/hydra/worker";
                    readOnly = true;
                  }
                  {
                    name = "postgres";
                    mountPath = pgDir;
                    readOnly = true;
                  }
                  {
                    name = "cache-key";
                    mountPath = "/run/hydra-cache";
                    readOnly = true;
                  }
                  {
                    name = "execution";
                    mountPath = "/execution";
                  }
                ]
                ++ lib.optional (inputCacheSecret != null) {
                  name = "input-cache";
                  mountPath = "/run/hydra/input-cache";
                  readOnly = true;
                }
                ++ lib.optional (inputCacheCaSecret != null) {
                  name = "input-cache-ca";
                  mountPath = "/run/hydra/input-cache-ca";
                  readOnly = true;
                }
                ++ lib.optional (cacheCredentialsSecret != null) {
                  name = "s3-credentials";
                  mountPath = "/run/hydra/s3-credentials";
                  readOnly = true;
                };
              }
            ];
            extra = {
              serviceAccountName = "hydra-cache-writer";
              nodeSelector."hydra.io/builder" = cfg.poolFor.${name};
              tolerations = [
                {
                  key = "hydra.io/builder";
                  operator = "Equal";
                  value = cfg.poolFor.${name};
                  effect = "NoSchedule";
                }
              ];
            }
            // lib.optionalAttrs pooled {
              affinity.podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution = [
                {
                  topologyKey = "kubernetes.io/hostname";
                  labelSelector.matchLabels."hydra.io/autoscale" = "true";
                }
              ];
            };
          };
        })
      ]
    ) workerNames
  )
)
