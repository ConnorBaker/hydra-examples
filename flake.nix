{
  description = "Deployable examples for the Hydra denotational-design branch";

  inputs = {
    hydra.url = "github:ConnorBaker/hydra/32859458738c9223fad08d9379d67ae4549f64db";
    nixpkgs.follows = "hydra/nixpkgs";
    flake-parts.url = "github:hercules-ci/flake-parts";
    flake-parts.inputs.nixpkgs-lib.follows = "nixpkgs";
    treefmt-nix.follows = "hydra/treefmt-nix";
  };

  outputs =
    inputs@{ flake-parts, treefmt-nix, ... }:
    flake-parts.lib.mkFlake { inherit inputs; } (
      let
        inherit (inputs) hydra nixpkgs;
        inherit (nixpkgs) lib;
        eksFleet = import ./examples/eks-fleet/manifests.nix { inherit lib; };
        mkEc2Fleet =
          settings:
          let
            args = { inherit hydra settings; };
            roles = import (hydra + "/examples/managed-cloud/roles.nix") {
              inherit hydra;
              inherit (settings) writer;
              executor = settings.execution;
            };
          in
          builtins.mapAttrs (
            name: node:
            nixpkgs.lib.nixosSystem {
              system = "x86_64-linux";
              modules = [
                (import ./modules/nixos/ec2.nix (args // { inherit name node; }))
                (
                  if node.role == "database" then
                    import ./modules/nixos/patroni.nix (args // { inherit name; })
                  else
                    roles.${node.role}
                )
              ];
            }
          ) settings.nodes;
        nixosHaFixture = {
          profile = "nixos-ha";
          region = "us-east-2";
          cache_bucket = "hydra-fixture-cache";
          writer = "writer.hydra.internal";
          execution = "10.42.0.20";
          ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture";
          nodes = {
            db1 = {
              role = "database";
              ip = "10.42.0.30";
            };
            db2 = {
              role = "database";
              ip = "10.42.1.30";
            };
            db3 = {
              role = "database";
              ip = "10.42.2.30";
            };
            front1 = {
              role = "frontend";
              ip = "10.42.0.21";
            };
            front2 = {
              role = "frontend";
              ip = "10.42.1.21";
            };
            execution = {
              role = "execution";
              ip = "10.42.0.20";
            };
          };
        };
      in
      {
        systems = [
          "x86_64-linux"
          "aarch64-linux"
          "aarch64-darwin"
        ];
        imports = [ treefmt-nix.flakeModule ];

        flake = {
          lib = { inherit mkEc2Fleet eksFleet; };
          nixosConfigurations = mkEc2Fleet nixosHaFixture;
        };

        perSystem =
          {
            config,
            system,
            pkgs,
            ...
          }:
          let
            appsPkg = import ./nix/apps.nix { inherit pkgs; };
            mkApp = description: drv: {
              type = "app";
              program = lib.getExe drv;
              meta.description = description;
            };
          in
          {
            treefmt = {
              projectRootFile = "flake.nix";
              programs.nixfmt.enable = true;
              programs.terraform = {
                enable = true;
                package = pkgs.opentofu;
              };
            };

            apps = {
              deploy-eks-fleet = mkApp "Bootstrap, install, smoke-test, and operate examples/eks-fleet" appsPkg.deployEksFleet;
              deploy-ec2 = mkApp "Fetch, install, bootstrap, and verify examples/nixos-ha and examples/managed-ec2" appsPkg.deployEc2;
              test-terraform = mkApp "Validate, test, and lint all example OpenTofu roots" appsPkg.testTerraform;
            };

            packages = lib.optionalAttrs (system == "x86_64-linux") {
              eks-fleet-image = import ./examples/eks-fleet/image.nix { inherit hydra pkgs; };
              eks-fleet-worker-image = hydra.packages.${system}.hydra-managed-warm-worker-postgres-pod-image;
            };

            checks = {
              terraform-lint = pkgs.runCommand "hydra-terraform-lint" { nativeBuildInputs = [ pkgs.tflint ]; } ''
                mkdir -p modules; cp -r ${./modules/terraform} modules/terraform
                cp -r ${./examples} examples
                tflint --recursive --config ${./.tflint.hcl}
                touch "$out"
              '';
              nix-lint = pkgs.runCommand "hydra-nix-lint" { nativeBuildInputs = [ pkgs.statix ]; } ''
                statix check ${./.}
                touch "$out"
              '';
              lambda-trigger = pkgs.runCommand "hydra-lambda-trigger" { nativeBuildInputs = [ pkgs.python3 ]; } ''
                export PYTHONDONTWRITEBYTECODE=1
                python3 -m unittest discover -s ${./examples/managed-ec2/lambda}
                touch "$out"
              '';
              apps-shellcheck = pkgs.runCommand "hydra-apps-shellcheck" { } ''
                test -x ${lib.getExe appsPkg.deployEksFleet}
                test -x ${lib.getExe appsPkg.deployEc2}
                test -x ${lib.getExe appsPkg.testTerraform}
                grep -Fq 'fleet.''${builtins.getEnv "HYDRA_HOST"}' ${lib.getExe appsPkg.deployEc2}
                grep -Fq -- '--rm -i --quiet' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'realpath -m' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'a221ea52eecf64f9a9006b608c029fc8c263c2a289af035d267a9c57a116aa79' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'stdin: $si, stdinOnce: $si' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'hydra-postgres-worker' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'ec2-smoke-' ${lib.getExe appsPkg.deployEc2}
                touch "$out"
              '';
            }
            // lib.optionalAttrs (system == "x86_64-linux") {
              builder-cache = import ./modules/nixos/cache-publisher/test.nix { inherit hydra pkgs; };
              eks-fleet-postgres = import ./examples/eks-fleet/test.nix { inherit hydra pkgs; };
              eks-fleet-k3s = import ./examples/eks-fleet/k3s-test.nix {
                inherit hydra nixpkgs pkgs;
                eksFleetImage = config.packages.eks-fleet-image;
                eksFleetWorkerImage = config.packages.eks-fleet-worker-image;
              };
              ec2-config =
                let
                  haFleet = mkEc2Fleet nixosHaFixture;
                  managedFleet = mkEc2Fleet {
                    profile = "managed-ec2";
                    region = "us-east-2";
                    cache_bucket = "hydra-fixture-cache";
                    writer = "rds.example.internal";
                    execution = "10.42.0.20";
                    inherit (nixosHaFixture) ssh_public_key;
                    nodes = {
                      inherit (nixosHaFixture.nodes) execution front1 front2;
                    };
                  };
                  database = haFleet.db1.config;
                  execution = haFleet.execution.config;
                  frontend = haFleet.front1.config;
                in
                assert database.services.patroni.settings.bootstrap.dcs.synchronous_mode_strict;
                assert database.services.etcd.enable;
                assert execution.systemd.services.hydra-cloud-worker.serviceConfig.ExecStart != "";
                assert builtins.elem "hydra-cache-publish.socket"
                  execution.systemd.services.hydra-cloud-worker.requires;
                assert execution.systemd.sockets.hydra-cache-publish.socketConfig.SocketMode == "0600";
                assert !(frontend.systemd.sockets ? hydra-cache-publish);
                assert frontend.systemd.services.hydra-cloud-controller.serviceConfig.User == "hydra-cloud";
                assert builtins.elem 8080 frontend.networking.firewall.allowedTCPPorts;
                assert !managedFleet.front1.config.services.haproxy.enable;
                assert
                  managedFleet.execution.config.systemd.services.hydra-cloud-worker.serviceConfig.ExecStart != "";
                pkgs.runCommand "hydra-ec2-config" { } "touch $out";
              eks-fleet-config =
                let
                  img = "example.invalid/hydra@sha256:${lib.concatStrings (lib.replicate 64 "0")}";
                  wImg = "example.invalid/hydra@sha256:${lib.concatStrings (lib.replicate 64 "1")}";
                  authA = "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "a")}";
                  authB = "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "b")}";
                  sources = {
                    a = {
                      source = "/nix/store/source/a.nix";
                      evaluationArgs = [
                        "--impure"
                        "--eval-store"
                        "daemon"
                      ];
                    };
                    b = {
                      source = "/nix/store/source/b.nix";
                      evaluationArgs = [
                        "--impure"
                        "--eval-store"
                        "daemon"
                      ];
                    };
                  };
                  mkReceipt = jobset: authority: evalHist: srcSvc: ledSvc: owner: {
                    project = "demo";
                    inherit jobset;
                    host = eksFleet.dnsHost "eval-${jobset}";
                    port = eksFleet.evalPort;
                    groupedManaged = true;
                    reserveWhileCold = true;
                    scalerElection = true;
                    managedWarmQueue = {
                      wireHistory = lib.concatStrings (lib.replicate 32 "a");
                      scope = lib.concatStrings (lib.replicate 64 "b");
                      evaluator = {
                        registry = {
                          service = srcSvc;
                          serviceFile = eksFleet.pgServiceFile;
                        };
                        ledger = {
                          service = ledSvc;
                          serviceFile = eksFleet.pgServiceFile;
                        };
                        evaluationOrigin = lib.concatStrings (lib.replicate 64 "1");
                        realizationOrigin = lib.concatStrings (lib.replicate 64 "2");
                        ledgerHistory = evalHist;
                        pool = "eval-pool";
                        resourceLimits = [
                          {
                            name = "cpu";
                            maximum = 4;
                          }
                        ];
                        invocationRange = {
                          inherit owner;
                          ranges = [
                            {
                              authority = "lane-a";
                              first = 1;
                              last = 1000;
                            }
                            {
                              authority = "lane-b";
                              first = 1001;
                              last = 2000;
                            }
                          ];
                        };
                      };
                      destination = {
                        registry = {
                          service = "managed";
                          serviceFile = eksFleet.pgServiceFile;
                        };
                        ledger = {
                          service = "managed";
                          serviceFile = eksFleet.pgServiceFile;
                        };
                        evaluationOrigin = lib.concatStrings (lib.replicate 64 "3");
                        realizationOrigin = lib.concatStrings (lib.replicate 64 "4");
                        ledgerHistory = lib.concatStrings (lib.replicate 32 "c");
                        pool = "managed-pool";
                        resourceLimits = [
                          {
                            name = "worker-a";
                            maximum = 1;
                          }
                          {
                            name = "worker-b";
                            maximum = 1;
                          }
                        ];
                      };
                      evaluationPlacement = {
                        worker = "eval";
                        operation = "3";
                        claimant = "4";
                        demand = [
                          {
                            name = "cpu";
                            units = 1;
                          }
                        ];
                      };
                      rule = {
                        inherit authority;
                        profile = owner;
                        name = [
                          "ci"
                          "job"
                        ];
                        output = "out";
                        originStore = "local";
                        storeDir = "/nix/store";
                        placements = [
                          {
                            id = "worker-a";
                            worker = "worker-a";
                            operation = "81";
                            claimant = "19";
                            profile = "builder";
                            targetStore = "local";
                            demand = [
                              {
                                name = "worker-a";
                                units = 1;
                              }
                            ];
                          }
                          {
                            id = "worker-b";
                            worker = "worker-b";
                            operation = "82";
                            claimant = "20";
                            profile = "builder";
                            targetStore = "local";
                            demand = [
                              {
                                name = "worker-b";
                                units = 1;
                              }
                            ];
                          }
                        ];
                      };
                    };
                  };
                  receiptA = mkReceipt "a" authA (lib.concatStrings (
                    lib.replicate 32 "d"
                  )) "source_a" "ledger_a" "lane-a";
                  receiptB = mkReceipt "b" authB (lib.concatStrings (
                    lib.replicate 32 "e"
                  )) "source_b" "ledger_b" "lane-b";
                  pgConf = eksFleet.pgServiceConf {
                    writer = "rds.example.internal";
                    password = "a\\b'c";
                  };
                  found = eksFleet.mkFoundation {
                    image = img;
                    albVpcCidr = "10.42.0.0/16";
                  };
                  evals = eksFleet.mkEvaluators {
                    image = img;
                    authorities = [
                      authA
                      authB
                    ];
                    inherit sources;
                    zones = [
                      "us-east-2a"
                      "us-east-2b"
                    ];
                  };
                  blds = eksFleet.mkBuilders {
                    workerImage = wImg;
                    inherit receiptA;
                    cacheBucket = "hydra-bucket";
                    region = "us-east-2";
                    advertisedDerivationCaches.builder = eksFleet.stagingUrl;
                    trustedPublicKeys = [ "staging-1:AAAA" ];
                  };
                  cp = eksFleet.mkControlPlane {
                    image = img;
                    inherit receiptA receiptB sources;
                    deploymentUids = [
                      "uid-a"
                      "uid-b"
                    ];
                    hostname = "hydra.example.internal";
                    certificateArn = "arn:aws:acm:us-east-2:123456789012:certificate/abc";
                    albVpcCidr = "10.42.0.0/16";
                  };
                  findBy = kind: name: lib.findFirst (o: o.kind == kind && o.metadata.name == name) null;
                  stagingDep = findBy "Deployment" "staging-cache" found.items;
                  evalADep = findBy "Deployment" "eval-a" evals.items;
                  evalBDep = findBy "Deployment" "eval-b" evals.items;
                  workerADep = findBy "Deployment" "worker-a" blds.items;
                  workerACm = lib.findFirst (
                    o: o.kind == "ConfigMap" && lib.hasPrefix "worker-a-" o.metadata.name
                  ) null blds.items;
                  workerACfg = builtins.fromJSON workerACm.data."worker.json";
                  scalerDep = findBy "Deployment" "scaler" cp.items;
                  gwDep = findBy "Deployment" "gateway" cp.items;
                  gwCm = lib.findFirst (
                    o: o.kind == "ConfigMap" && lib.hasPrefix "gateway-" o.metadata.name
                  ) null cp.items;
                  gwCfg = builtins.fromJSON gwCm.data."gateway.json";
                  gwIngress = findBy "Ingress" "gateway" cp.items;
                  coordDep = findBy "Deployment" "coordinator" cp.items;
                  pgVolSecret =
                    dep:
                    (lib.findFirst (v: v.name == "postgres") null dep.spec.template.spec.volumes).secret.secretName;
                in
                assert lib.hasInfix "password=a\\b'c\n" pgConf;
                assert lib.hasInfix "sslmode=verify-full\n" pgConf;
                assert
                  !(builtins.any (o: o.kind == "PersistentVolumeClaim" || o.kind == "StorageClass") found.items);
                assert stagingDep.spec.replicas == 2;
                assert findBy "PodDisruptionBudget" "staging-cache" found.items != null;
                assert !(evalADep.spec.template.spec ? nodeSelector) && (evalADep.spec.template.spec ? affinity);
                assert workerADep.spec.replicas == 0;
                assert workerADep.spec.template.spec.serviceAccountName == "hydra-cache-writer";
                assert !(workerADep.spec.template.spec ? securityContext);
                assert !(builtins.any (v: v ? hostPath) workerADep.spec.template.spec.volumes);
                assert workerACfg.publicationCache.privateS3Cache.bucket == "hydra-bucket";
                assert workerACfg.advertisedDerivationCaches.builder == eksFleet.stagingUrl;
                assert gwDep.spec.replicas == 2;
                assert gwIngress.spec.ingressClassName == "alb";
                assert
                  gwIngress.metadata.annotations."alb.ingress.kubernetes.io/healthcheck-path" == "/api/v1/ready";
                assert gwIngress.metadata.annotations."alb.ingress.kubernetes.io/inbound-cidrs" == "10.42.0.0/16";
                assert !(coordDep.spec.template.spec ? serviceAccountName);
                assert builtins.length coordDep.spec.template.spec.containers == 4;
                assert pgVolSecret evalADep == "hydra-postgres-eval-a";
                assert pgVolSecret evalBDep == "hydra-postgres-eval-b";
                assert pgVolSecret workerADep == "hydra-postgres-worker";
                assert pgVolSecret scalerDep == "hydra-postgres-worker";
                assert pgVolSecret coordDep == "hydra-postgres-control";
                assert pgVolSecret gwDep == "hydra-postgres-control";
                assert (builtins.elemAt gwCfg.jobsets 0).evaluationArgs == sources.a.evaluationArgs;
                assert workerACfg.importAdvertisedSignatures == true;
                assert
                  !(lib.hasInfix "store copy-sigs" (
                    builtins.elemAt (builtins.elemAt workerADep.spec.template.spec.containers 0).command 2
                  ));
                assert
                  !(
                    (eksFleet.workerConfig {
                      inherit receiptA;
                      claimant = "19";
                      cacheBucket = "hydra-bucket";
                      region = "us-east-2";
                    })
                      ? importAdvertisedSignatures
                  );
                assert (builtins.elemAt gwCfg.remote.managedWarmQueues 0).managedSuccessor.authority == authB;
                assert (builtins.elemAt gwCfg.remote.managedWarmQueues 1).managedSuccessor.authority == authA;
                assert
                  eksFleet.safetyFingerprint receiptA receiptB
                  == eksFleet.safetyFingerprint (receiptA // { host = "other.dns.local"; }) receiptB;
                pkgs.runCommand "hydra-eks-fleet-config" { } "touch $out";
            };

            devShells.default = pkgs.mkShell {
              packages = with pkgs; [
                awscli2
                curl
                jq
                kubectl
                kubernetes-helm
                openssl
                opentofu
                postgresql
                python3
                skopeo
                ssm-session-manager-plugin
                statix
                tflint
              ];
            };
          };
      }
    );
}
