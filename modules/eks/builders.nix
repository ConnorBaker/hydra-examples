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
    mount
    privateSecret
    ;
in
{
  workerImage,
  nativeCache ? null,
  cacheImage ? null,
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
  native = nativeCache != null;
  gateway =
    if native then
      import ./cloud-cache.nix {
        inherit lib;
        cache = nativeCache;
        image = cacheImage;
        reader = false;
      }
    else
      { volumes = [ ]; };
  keyed = secretName: key: {
    inherit secretName;
    items = [
      {
        inherit key;
        path = key;
      }
    ];
  };
  shared = [
    (mount "postgres" pgDir { secret = privateSecret pgSecretWorker; })
    (mount "cache-key" "/run/hydra-cache" { secret = privateSecret cacheKeySecret; })
    (mount "execution" "/execution" { emptyDir = { }; })
  ]
  ++ lib.optional (inputCacheSecret != null) (
    mount "input-cache" "/run/hydra/input-cache" {
      secret = keyed inputCacheSecret "netrc" // {
        defaultMode = 256;
      };
    }
  )
  ++ lib.optional (inputCacheCaSecret != null) (
    mount "input-cache-ca" "/run/hydra/input-cache-ca" {
      secret = keyed inputCacheCaSecret "ca.crt";
    }
  )
  ++ lib.optional (cacheCredentialsSecret != null) (
    mount "s3-credentials" "/run/hydra/s3-credentials" {
      secret = keyed cacheCredentialsSecret "credentials" // {
        defaultMode = 256;
      };
    }
  );
in
assert
  !native
  || (
    cacheCredentialsSecret == null && nativeCache.bucket == cacheBucket && nativeCache.region == region
  );
k8sList (
  lib.concatMap (
    name:
    let
      inherit (slots.${name}) claimant;
      sel = workerSel name claimant;
      cm = mkCm {
        inherit name;
        data."worker.json" = cfg.workerConfig {
          cacheUrl = if native then "http://127.0.0.1:18082/cache" else null;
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
      mounts = [ (mount "worker" "/run/hydra/worker" { configMap.name = cm.name; }) ] ++ shared;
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
          volumes = map (v: v.volume) mounts ++ gateway.volumes;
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
              ]
              ++ lib.optional (!native) {
                name = "AWS_CA_BUNDLE";
                value = "/etc/ssl/certs/ca-bundle.crt";
              }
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
              volumeMounts = map (v: v.mount) mounts;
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
            ]
            ++ lib.optional (native && nativeCache.provider == "azure" && cfg.poolFor.${name} == "burst") {
              key = "kubernetes.azure.com/scalesetpriority";
              operator = "Equal";
              value = "spot";
              effect = "NoSchedule";
            };
          }
          // lib.optionalAttrs native { inherit (gateway) initContainers; }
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
