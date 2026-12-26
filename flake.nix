{
  description = "Deployable examples for the Hydra denotational-design branch";

  inputs = {
    hydra.url = "github:ConnorBaker/hydra/57fd6fd54a3a5f9caa45639606a4cc288ccefe61";
    # No implicit upgrade of the fixed EC2 deployment or its existing histories.
    hydra-fixed = {
      url = "github:ConnorBaker/hydra/d289fb7744b1b96fd493f43f8458244e10880e95";
      # Both published sources have the identical flake.lock.
      inputs = {
        crane.follows = "hydra/crane";
        flake-compat.follows = "hydra/flake-compat";
        iets.follows = "hydra/iets";
        nix.follows = "hydra/nix";
        nix-eval-jobs.follows = "hydra/nix-eval-jobs";
        nix-grpc-store.follows = "hydra/nix-grpc-store";
        nixpkgs.follows = "hydra/nixpkgs";
        treefmt-nix.follows = "hydra/treefmt-nix";
        tribuchet.follows = "hydra/tribuchet";
      };
    };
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
          assert lib.assertMsg (
            !(settings ? static_fleet) && !(settings ? shared_evaluation)
          ) "Use mkStaticEc2 for grouped inventory, not the fixed installer";
          let
            hydra = inputs.hydra-fixed;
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
          nixosModules.ec2-capacity = import ./modules/ec2/capacity-service.nix;
          lib = {
            inherit mkEc2Fleet eksFleet;
            mkStaticEc2 =
              deployment:
              let
                group = import ./modules/ec2/inventory.nix { inherit lib deployment; };
              in
              group
              // {
                databaseSystems = lib.mapAttrs (
                  name: node:
                  nixpkgs.lib.nixosSystem {
                    system = "x86_64-linux";
                    modules = [
                      { services.amazon-ssm-agent.enable = true; }
                      (import ./modules/nixos/ec2.nix {
                        inherit hydra name node;
                        settings = deployment;
                      })
                      (import ./modules/nixos/patroni.nix {
                        inherit hydra name;
                        settings = deployment;
                      })
                    ];
                  }
                ) group.databases;
                applicationSystems = import ./modules/ec2/applications.nix {
                  inherit
                    hydra
                    nixpkgs
                    deployment
                    group
                    ;
                };
              };
            mkStaticInventory = args: import ./modules/nixos/fleet-inventory.nix (args // { inherit lib; });
            mkHydraFleet = args: import ./modules/hydra (args // { inherit lib; });
          };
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
            ec2Python = pkgs.python3.withPackages (p: [ p.botocore ]);
            preflightProgram = pkgs.linkFarm "hydra-ec2-preflight-python" {
              "__main__.py" = ./modules/ec2/termination.py;
              "host_identity.py" = ./modules/ec2/host_identity.py;
            };
            ec2Preflight = pkgs.writeShellApplication {
              name = "check-ec2-termination";
              text = ''
                exec ${ec2Python}/bin/python3 -I ${preflightProgram} "$@"
              '';
            };
            appsPkg = import ./nix/apps.nix {
              inherit pkgs;
              source = inputs.self.outPath;
            };
            historyHandover =
              sharedEvaluation:
              let
                client = import ./modules/history { inherit pkgs; };
                next = import ./examples/eks-fleet/test.nix {
                  inherit hydra pkgs sharedEvaluation;
                  history = { inherit client; };
                };
              in
              import ./examples/eks-fleet/test.nix {
                hydra = inputs.hydra-fixed;
                inherit pkgs;
                oldStream = true;
                history = { inherit client next; };
              };
            # Opt-in, independently reproducible scheduler comparisons.
            # A single profile does not boot VMs or contact a real cluster.
            previousTransfer =
              oldest: visit:
              let
                fixed = inputs.hydra-fixed;
                prior = builtins.getFlake "github:ConnorBaker/hydra/7b3457aecdf2b2835441666c17e0490e704e8219";
                installed = if oldest then prior else fixed;
              in
              assert !oldest || prior.narHash == "sha256-+j24P+y1LrdotuYFCf5/KxjGMg66+Sxbb+CJo41Y+aY=";
              import ./examples/eks-fleet/test.nix {
                hydra = installed;
                pkgs = installed.inputs.nixpkgs.legacyPackages.${system};
                accountingProbe = true;
                oldStream = true;
                upgradeTo = if oldest then fixed.packages.${system} else null;
                nextVisit = if visit then hydra.packages.${system}.hydra-evaluation-reconciler-postgres else null;
              };
            # The no-ticket disposition is a property of the original v1
            # client, not something a v2 client may apply to a v1 ledger.
            legacyTransfer =
              parallelJournal:
              import ./examples/eks-fleet/test.nix {
                hydra = inputs.hydra-fixed;
                pkgs = inputs.hydra-fixed.inputs.nixpkgs.legacyPackages.${system};
                inherit parallelJournal;
                oldStream = true;
              };
            checkpoint =
              checkpointBarrier:
              import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs checkpointBarrier;
              };
            # Only these tested releases predate verified poller diagnostics.
            # Unknown inputs must meet the new contract, not self-select a
            # weaker expectation from their stderr or implementation text.
            checkpointPoll =
              gate:
              let
                legacy = builtins.elem (hydra.rev or null) [
                  "e974bed7380fa85550a790012a0f15a3886f0fdc"
                  "1adb9c20d046870a390576959447e7e1c2638afd"
                  "83b0600ba5e606759bdb371a714aa39477f73364"
                ];
              in
              checkpoint (if legacy then "legacy-${gate}" else "poll-${gate}");
            placement = profile: import ./examples/eks-fleet/test.nix { inherit hydra pkgs profile; };
            expansion =
              migration:
              import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs migration;
                expansionProbe = true;
              };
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
              upgrade-history = mkApp "Archive drained v1 and fence retries from a fresh v2 group" (
                import ./modules/history { inherit pkgs; }
              );
              check-ec2-termination = mkApp "Read-only EC2 termination preflight for a grouped systemd fleet" ec2Preflight;
              deploy-eks-fleet = mkApp "Bootstrap, install, smoke-test, and operate examples/eks-fleet" appsPkg.deployEksFleet;
              deploy-ec2 = mkApp "Fetch, install, bootstrap, and verify examples/nixos-ha and examples/managed-ec2" appsPkg.deployEc2;
              test-terraform = mkApp "Validate, test, and lint all example OpenTofu roots" appsPkg.testTerraform;
            };

            packages = lib.optionalAttrs (system == "x86_64-linux") {
              postgres-linkage = import ./tests/fleet/postgres-linkage.nix { inherit hydra pkgs; };
              # Within-v1 recovery and the two v2 refusal checks are all
              # successful builds. A different refusal is not compatibility.
              evaluator-upgrade = previousTransfer true false;
              evaluator-transition = previousTransfer false true;
              evaluator-transition-legacy = previousTransfer true true;
              evaluator-accounting = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                accountingProbe = true;
              };
              # Keep transient roster refusals visible even if the next
              # cycle delivers the exact ordinary request without repair.
              evaluator-prestart = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "strict";
              };
              evaluator-repair-only = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "repair-only";
              };
              # Compare explicit settlement with the published opt-in,
              # from the outset or after the original delivery.
              evaluator-auto-settle = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "auto-settle";
              };
              evaluator-auto-repair = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "auto-repair";
              };
              evaluator-interleaved = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "interleaved";
              };
              evaluator-headroom-control = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "headroom";
              };
              evaluator-exhaustion = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "repeat";
              };
              checkpoint-registration = checkpoint "visit-registration";
              checkpoint-report = checkpoint "visit-report";
              checkpoint-poll-registration = checkpointPoll "registration";
              checkpoint-poll-report = checkpointPoll "report";
              checkpoint-poll-unavailable = checkpointPoll "unavailable";
              historical-reads = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                load = true;
                historicalReads = true;
              };
              parallel-transfer = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                parallelJournal = "match";
              };
              parallel-mismatch = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                parallelJournal = "mismatch";
              };
              parallel-unmatched = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                parallelJournal = "unmatched";
              };
              parallel-conflict = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                parallelJournal = "conflict";
              };
              roster-native-refusal = expansion "native";
              roster-held = expansion "held";
              roster-held-zero = expansion "zero";
              roster-revisit = expansion "revisit";
              roster-revisit-zero = expansion "revisit-zero";
              roster-retry = expansion "retry";
              roster-cold = expansion "cold";
              roster-before-install = expansion "before-install";
              scheduler-profile-1 = placement {
                slots = 1;
                demand = 1;
              };
              scheduler-profile-pilot = placement {
                slots = 2;
                runs = 1;
              };
              scheduler-profile-2 = placement { slots = 2; };
              scheduler-profile-4 = placement { slots = 4; };
              scheduler-profile-8 = placement { slots = 8; };
              scheduler-profile-16 = placement { slots = 16; };
              scheduler-profile-32 = placement { slots = 32; };
              scheduler-profile-demand = placement {
                slots = 8;
                demand = 4;
              };
              scheduler-profile-held = placement {
                slots = 8;
                held = 2;
              };
              scheduler-profile-busy = placement {
                slots = 8;
                held = 2;
                occupied = 2;
              };
              scheduler-profile-one-lane = placement {
                slots = 8;
                lanes = 1;
              };
              scheduler-profile-native = placement {
                slots = 8;
                native = 1;
              };
              scheduler-profile-pair = placement {
                slots = 8;
                controllers = 2;
                native = 1;
              };
              scheduler-profile-recovery = placement {
                slots = 8;
                controllers = 2;
                native = 1;
                recovery = 1;
                runs = 6;
              };
              scheduler-profile-cli =
                (import ./tests/fleet/scheduler-timing.nix { inherit hydra pkgs; }).typecheck;
              scheduler-stop = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                shutdownProbe = true;
              };
              charged-stop = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                chargedStop = true;
              };
              # Twelve VMs; real application work during writer promotion.
              systemd-fleet-patroni = import ./tests/systemd-fleet {
                inherit hydra pkgs;
                patroni = true;
              };
              # Independent install: move the crashes to delivery, placement,
              # publication backpressure and a nonterminal evaluator report.
              systemd-fleet-patroni-boundaries = import ./tests/systemd-fleet {
                inherit hydra pkgs;
                patroni = true;
                boundaries = true;
              };
              # Repeat the full systemd drill losing the other controller.
              systemd-fleet-peer-loss = import ./tests/systemd-fleet {
                inherit hydra pkgs;
                losePeer = true;
              };
              systemd-fleet-capacity = import ./tests/systemd-fleet {
                inherit hydra pkgs;
                capacity = true;
              };
              # Two live K3s service nodes plus PostgreSQL. No builders.
              eks-fleet-k3s-controls = import ./examples/eks-fleet/k3s-test.nix {
                inherit hydra nixpkgs pkgs;
                inherit (appsPkg) deployEksFleet;
                elastic = true;
                load = true;
                eksFleetImage = import ./examples/eks-fleet/image.nix {
                  inherit hydra pkgs;
                  load = true;
                };
                eksFleetWorkerImage = config.packages.eks-fleet-worker-image;
              };
              # Eleven VMs; opt-in rather than part of every flake check.
              eks-fleet-k3s-load = import ./examples/eks-fleet/k3s-test.nix {
                inherit hydra nixpkgs pkgs;
                inherit (appsPkg) deployEksFleet;
                load = true;
                eksFleetImage = import ./examples/eks-fleet/image.nix {
                  inherit hydra pkgs;
                  load = true;
                };
                eksFleetWorkerImage = config.packages.eks-fleet-worker-image;
              };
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
              static-checkpoints = pkgs.runCommand "hydra-static-checkpoints" { } ''
                export PYTHONPATH=${./modules/nixos}
                ${pkgs.python3}/bin/python3 -B ${./tests/systemd-fleet/test_install.py} -v
                touch "$out"
              '';
              capacity-election = import ./tests/ec2/coordination.nix { inherit pkgs; };
              distributed-ec2 = pkgs.runCommand "hydra-distributed-ec2-tests" { } ''
                export PYTHONPATH=${./modules/ec2}:${./examples/managed-ec2}:${./examples/managed-ec2/lambda}:${./modules/hydra}
                ${
                  pkgs.python3.withPackages (p: [ p.aiohttp ])
                }/bin/python3 -B -m unittest discover -vs ${./tests/ec2} -p test_distributed.py
                ${pkgs.python3}/bin/python3 -B ${./tests/ec2/test_service_pool.py} -v
                touch "$out"
              '';
              static-operator = pkgs.runCommand "hydra-static-operator-tests" { } ''
                export PYTHONPATH=${./modules/ec2}
                ${pkgs.python3}/bin/python3 -B ${./tests/ec2/test_operator.py} -v
                touch "$out"
              '';
              ec2-actuator = import ./tests/ec2/elected.nix {
                inherit pkgs;
                workload = config.checks.eks-fleet-postgres-load;
              };
              ec2-lifecycle =
                let
                  pools = (builtins.fromJSON (builtins.readFile ./examples/eks-fleet/load.tfvars.json)).builder_pools;
                  roster = import ./examples/eks-fleet/pools.nix { inherit lib pools; };
                in
                pkgs.runCommand "hydra-ec2-lifecycle-model"
                  { LIFECYCLE = builtins.toJSON { inherit pools roster; }; }
                  ''
                    export AWS_EC2_METADATA_DISABLED=true PYTHONDONTWRITEBYTECODE=1
                    export PYTHONPATH=${./modules/ec2}
                    ${ec2Python}/bin/python3 -m unittest discover -vs ${./tests/ec2} -p test_lifecycle.py
                    touch "$out"
                  '';
              ec2-termination = pkgs.runCommand "hydra-ec2-termination" { } ''
                export AWS_EC2_METADATA_DISABLED=true PYTHONDONTWRITEBYTECODE=1
                export PYTHONPATH=${./modules/ec2}
                export SIMULATE_FILE=${./tests/systemd-fleet/provider.py}
                ${ec2Python}/bin/python3 -m unittest discover -vs ${./tests/ec2} -p test_termination.py
                ${lib.getExe ec2Preflight} --help
                touch "$out"
              '';
              lambda-trigger = pkgs.runCommand "hydra-lambda-trigger" { nativeBuildInputs = [ pkgs.python3 ]; } ''
                export PYTHONDONTWRITEBYTECODE=1
                python3 -m unittest discover -s ${./examples/managed-ec2/lambda}
                touch "$out"
              '';
              apps-shellcheck = pkgs.runCommand "hydra-apps-shellcheck" { nativeBuildInputs = [ pkgs.jq ]; } ''
                test -x ${lib.getExe appsPkg.deployEksFleet}
                test -x ${lib.getExe appsPkg.deployEc2}
                test -x ${lib.getExe appsPkg.testTerraform}
                grep -Fq 'fleet.''${builtins.getEnv "HYDRA_HOST"}' ${lib.getExe appsPkg.deployEc2}
                grep -Fq -- '--rm -i --quiet' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'realpath -m' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'a221ea52eecf64f9a9006b608c029fc8c263c2a289af035d267a9c57a116aa79' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'stdin: $si, stdinOnce: $si' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'name=hydra-postgres-$role' ${lib.getExe appsPkg.deployEksFleet}
                grep -Fq 'ec2-smoke-' ${lib.getExe appsPkg.deployEc2}
                bash ${./tests/ec2/fixed-smoke.sh} ${lib.getExe appsPkg.deployEc2}
                touch "$out"
              '';
            }
            // lib.optionalAttrs (system == "x86_64-linux") {
              documentation = import ./tests/docs {
                inherit pkgs;
                src = inputs.self.outPath;
                targets = builtins.mapAttrs (_: builtins.attrNames) { inherit (config) apps checks packages; };
              };
              fleet-contracts = import ./tests/contracts { inherit pkgs appsPkg; };
              bootstrap-contract =
                pkgs.runCommand "hydra-bootstrap-contract"
                  {
                    nativeBuildInputs = [
                      pkgs.postgresql
                      pkgs.python3
                    ];
                  }
                  ''
                    timeout 90 python3 -IB ${./tests/ec2/bootstrap_contract.py} \
                      ${appsPkg.staticOperator.bootstrap} ${appsPkg.fleetOperator.bootstrap} \
                      ${./modules/hydra/bootstrap-rds.sql}
                    touch "$out"
                  '';
              input-staging = import ./tests/fleet/staging.nix { inherit hydra pkgs; };
              builder-cache = import ./modules/nixos/cache-publisher/test.nix { inherit hydra pkgs; };
              grouped-patroni = import ./tests/ec2/patroni.nix { inherit hydra pkgs; };
              replay-guard = import ./tests/ec2/replay.nix { inherit hydra pkgs; };
              systemd-fleet = import ./tests/systemd-fleet { inherit hydra pkgs; };
              eks-fleet-credentials = import ./examples/eks-fleet/credentials-test.nix {
                inherit pkgs;
                inherit (appsPkg) deployEksFleet;
              };
              # Offline identity and routing controls only. The opt-in VM in
              # tests/upstream-recovery uses a different Hydra, never the pin.
              listener-retirement = pkgs.runCommand "hydra-listener-retirement-controls" { } ''
                export PYTHONPATH=${./modules/evaluator-surge}:${./modules/ec2}
                ${pkgs.python3}/bin/python3 -B -m unittest discover -vs ${./tests/upstream-recovery/scale-in}
                touch "$out"
              '';
              shared-evaluation = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                sharedEvaluation = true;
              };
              postgres-client = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                clientProbe = true;
              };
              eks-fleet-postgres-load = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                load = true;
              };
              registration-guard = previousTransfer false false;
              legacy-unmatched = legacyTransfer "unmatched";
              legacy-conflict = legacyTransfer "conflict";
              # Alias the packages so flake check enforces the same contracts,
              # including exact read-only refusal of both installed v1 pairs.
              inherit (config.packages)
                evaluator-transition
                evaluator-transition-legacy
                evaluator-prestart
                evaluator-repair-only
                historical-reads
                parallel-unmatched
                parallel-conflict
                roster-cold
                roster-held
                roster-held-zero
                roster-retry
                roster-revisit
                roster-revisit-zero
                ;
              # Characterize bounded safety, not continuous availability.
              evaluator-outage-safety = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                outage = true;
              };
              history-upgrade = historyHandover false;
              history-upgrade-shared = historyHandover true;
              descriptor-wire =
                let
                  codec = hydra.packages.${system}.hydra-lean-runtime.interpreterFor [
                    "services/evaluation-reconciler-postgres/HydraEvaluationReconcilerPostgresMain.lean"
                  ];
                in
                pkgs.runCommand "hydra-descriptor-wire" { } ''
                  ${codec}/bin/hydra-lean --run ${./tests/fleet/Descriptor.lean} > "$out"
                  cat "$out"
                '';
              claim-fence = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                entryProbe = true;
              };
              fallback-race = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                fallbackProbe = true;
              };
              roster-expansion = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                expansionProbe = true;
              };
              reverse-succession = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "current";
              };
              late-evaluator = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "late";
              };
              reverse-capacity-control = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                reverse = "legacy";
              };
              eks-fleet-postgres = import ./examples/eks-fleet/test.nix {
                inherit hydra pkgs;
                inherit (appsPkg) smoke;
              };
              eks-fleet-k3s = import ./examples/eks-fleet/k3s-test.nix {
                inherit hydra nixpkgs pkgs;
                inherit (appsPkg) deployEksFleet;
                eksFleetImage = config.packages.eks-fleet-image;
                eksFleetWorkerImage = config.packages.eks-fleet-worker-image;
              };
              ec2-config =
                let
                  hostDecoder = hydra.packages.${system}.hydra-lean-runtime.interpreterFor [
                    "services/scheduler-postgres/HydraSchedulerPostgresMain.lean"
                  ];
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
                pkgs.runCommand "hydra-ec2-config" { } ''
                  ${hostDecoder}/bin/hydra-lean --run ${./tests/ec2/HostConfig.lean} \
                    ${hydra}/docs/manual/HydraDocs/Deployment/Autoscaling.lean
                  touch $out
                '';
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
                  capacity = import ./examples/eks-fleet/service-capacity.nix { inherit lib; };
                  external = eksFleet.mkFoundation {
                    image = img;
                    includeBuiltInStaging = false;
                  };
                  servicePods = foundation: foundation.items ++ evals.items ++ cp.items;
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
                assert import ./examples/eks-fleet/control-scaling-test.nix {
                  inherit
                    lib
                    found
                    external
                    evals
                    cp
                    blds
                    ;
                };
                assert capacity.fits (servicePods found);
                assert capacity.fits (servicePods external);
                assert !(capacity.fits (servicePods found ++ [ coordDep ]));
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
                import ./tests/fleet/model.nix {
                  inherit (appsPkg) smoke;
                  objects = blds.items ++ cp.items;
                  inherit
                    pkgs
                    eksFleet
                    receiptA
                    receiptB
                    ;
                };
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
