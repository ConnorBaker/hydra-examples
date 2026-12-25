{
  lib,
  builderPools ? null,
  sharedEvaluation ? false,
}:
let
  cfg = import ./config.nix { inherit lib builderPools sharedEvaluation; };
  inherit (cfg)
    namespace
    plannerName
    gatewayName
    coordinatorName
    scalerName
    stagingName
    evalPort
    workerPort
    plannerPort
    stagingPort
    slots
    workerNames
    evaluatorNames
    evaluatorServices
    pgSecretControl
    pgSecretWorker
    pgSecretEvalA
    pgSecretEvalB
    pgDir
    cacheKeySecret
    stagingKeySecret
    ;

  shortHash = value: builtins.substring 0 10 (builtins.hashString "sha256" (builtins.toJSON value));
  labels = name: { "app.kubernetes.io/name" = name; };
  workerSel = name: claimant: {
    "hydra.io/worker" = name;
    "hydra.io/claimant" = claimant;
    "hydra.io/autoscale" = "true";
  };
  k8sList = items: {
    apiVersion = "v1";
    kind = "List";
    inherit items;
  };

  res =
    {
      apiVersion ? "v1",
      kind,
      name,
      namespaced ? true,
      annotations ? null,
      resLabels ? null,
      extra ? { },
    }:
    {
      inherit apiVersion kind;
      metadata = {
        inherit name;
      }
      // lib.optionalAttrs namespaced { inherit namespace; }
      // lib.optionalAttrs (annotations != null) { inherit annotations; }
      // lib.optionalAttrs (resLabels != null) { labels = resLabels; };
    }
    // extra;

  mkSvc =
    {
      name,
      ports,
      selector ? labels name,
      h2c ? false,
    }:
    res {
      kind = "Service";
      inherit name;
      extra.spec = {
        inherit selector;
        ports = lib.mapAttrsToList (
          k: p:
          {
            name = k;
            port = p;
            targetPort = p;
          }
          // lib.optionalAttrs h2c { appProtocol = "kubernetes.io/h2c"; }
        ) ports;
      };
    };

  mkCm =
    {
      name,
      data,
    }:
    let
      rendered = builtins.mapAttrs (_: v: if builtins.isString v then v else builtins.toJSON v) data;
      cmName = "${name}-${shortHash rendered}";
    in
    {
      name = cmName;
      object = res {
        kind = "ConfigMap";
        name = cmName;
        extra = {
          immutable = true;
          data = rendered;
        };
      };
    };

  mkPdb = name: {
    apiVersion = "policy/v1";
    kind = "PodDisruptionBudget";
    metadata = { inherit name namespace; };
    spec = {
      minAvailable = 1;
      selector.matchLabels = labels name;
    };
  };

  mkNetPol = name: target: ingress: {
    apiVersion = "networking.k8s.io/v1";
    kind = "NetworkPolicy";
    metadata = { inherit name namespace; };
    spec = {
      podSelector.matchLabels = target;
      policyTypes = [ "Ingress" ];
      inherit ingress;
    };
  };

  podRule = peers: ports: {
    from = map (p: { podSelector.matchLabels = p; }) peers;
    ports = map (port: {
      protocol = "TCP";
      inherit port;
    }) ports;
  };

  mkContainer =
    {
      image,
      name,
      command ? null,
      args ? [ ],
      volumeMounts ? [ ],
      cpu ? "250m",
      memory ? "512Mi",
      nonRoot ? false,
      extra ? { },
    }:
    {
      inherit
        image
        name
        args
        volumeMounts
        ;
      resources.requests = { inherit cpu memory; };
      securityContext = {
        allowPrivilegeEscalation = false;
        readOnlyRootFilesystem = true;
        capabilities.drop = [ "ALL" ];
      }
      // lib.optionalAttrs nonRoot {
        runAsUser = 1000;
        runAsGroup = 1000;
        runAsNonRoot = true;
      };
    }
    // lib.optionalAttrs (command != null) { inherit command; }
    // extra;

  mkPod =
    {
      containers,
      volumes,
      nonRoot ? false,
      seccomp ? true,
      spreadLabel ? null,
      extra ? { },
    }:
    {
      automountServiceAccountToken = false;
      terminationGracePeriodSeconds = 60;
      inherit containers volumes;
    }
    // lib.optionalAttrs (seccomp || nonRoot) {
      securityContext =
        lib.optionalAttrs seccomp { seccompProfile.type = "RuntimeDefault"; }
        // lib.optionalAttrs nonRoot { fsGroup = 1000; };
    }
    // lib.optionalAttrs (spreadLabel != null) {
      topologySpreadConstraints = [
        {
          maxSkew = 1;
          topologyKey = "topology.kubernetes.io/zone";
          whenUnsatisfiable = "ScheduleAnyway";
          labelSelector.matchLabels = spreadLabel;
        }
      ];
    }
    // extra;

  mkDep =
    {
      name,
      pod,
      selector ? labels name,
      replicas ? 1,
      rolling ? false,
      podAnnotations ? null,
      resLabels ? null,
      resAnnotations ? null,
    }:
    res {
      apiVersion = "apps/v1";
      kind = "Deployment";
      inherit name resLabels;
      annotations = resAnnotations;
      extra.spec = {
        inherit replicas;
        selector.matchLabels = selector;
        strategy =
          if rolling then
            {
              type = "RollingUpdate";
              rollingUpdate = {
                maxUnavailable = 0;
                maxSurge = 1;
              };
            }
          else
            { type = "Recreate"; };
        template = {
          metadata = {
            labels = selector;
          }
          // lib.optionalAttrs (podAnnotations != null) { annotations = podAnnotations; };
          spec = pod;
        };
      };
    };

  daemonVolumes = [
    {
      name = "nix-store";
      hostPath = {
        path = "/nix/store";
        type = "DirectoryOrCreate";
      };
    }
    {
      name = "nix-socket";
      hostPath = {
        path = "/nix/var/nix/daemon-socket";
        type = "DirectoryOrCreate";
      };
    }
    {
      name = "nix-roots";
      hostPath = {
        path = "/var/lib/hydra-nix";
        type = "DirectoryOrCreate";
      };
    }
  ];
  daemonMounts = [
    {
      name = "nix-store";
      mountPath = "/host/nix/store";
      readOnly = true;
    }
    {
      name = "nix-socket";
      mountPath = "/nix/var/nix/daemon-socket";
      readOnly = true;
    }
    {
      name = "nix-roots";
      mountPath = "/var/lib/hydra-nix";
      readOnly = false;
    }
  ];

  mkFoundation =
    {
      image,
      albVpcCidr ? null,
      includeBuiltInStaging ? true,
    }:
    let
      workerSels = map (n: workerSel n slots.${n}.claimant) workerNames;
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
      ++ lib.optionals includeBuiltInStaging [
        (mkSvc {
          name = stagingName;
          ports.http = stagingPort;
        })
        (mkNetPol stagingName (labels stagingName) [ (podRule workerSels [ stagingPort ]) ])
        (mkDep {
          name = stagingName;
          replicas = 2;
          rolling = true;
          pod = mkPod {
            spreadLabel = labels stagingName;
            volumes = daemonVolumes ++ [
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
                volumeMounts = daemonMounts ++ [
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
      ++ lib.concatMap (name: [
        (mkSvc {
          inherit name;
          ports.grpc = evalPort;
          h2c = true;
        })
        (mkNetPol name (labels name) [
          (podRule [ (labels gatewayName) (labels coordinatorName) ] [ evalPort ])
        ])
      ]) evaluatorNames
      ++ lib.concatLists (
        map (
          name:
          let
            sel = workerSel name slots.${name}.claimant;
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
        ) workerNames
      )
    );

  mkEvaluators =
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
            prepMounts = daemonMounts ++ [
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
                volumes = daemonVolumes ++ [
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
    );

  mkBuilders =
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
                // lib.optionalAttrs (builderPools != null) {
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
    );

  mkControlPlane =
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
      private = import ./private-postgres.nix;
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
              private.volume
            ];
            extra = (spec.extra or { }) // {
              initContainers = [ (private.init // { inherit image; }) ];
            };
          }
        );
      pgMount = {
        name = private.volume.name;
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
      ++ lib.optional (hostname != null && certificateArn != null) (res {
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
      })
    );
in
cfg
// {
  inherit
    mkFoundation
    mkEvaluators
    mkBuilders
    mkControlPlane
    ;
}
