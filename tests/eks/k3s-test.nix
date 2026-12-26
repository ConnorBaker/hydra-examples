# End-to-end NixOS K3s VM check for examples/eks-fleet.
# Exercises the real manifests.nix, .#eks-fleet-image, .#eks-fleet-worker-image,
# bootstrap-rds.sql over TLS verify-full + SCRAM-SHA-256, CoreDNS, NetworkPolicies,
# 2-AZ service nodes + isolated builder nodes (no host Nix daemon), real Iets,
# signed staging-cache, leader-elected scaler RBAC waking both workers from 0 -> 1
# and back to 0, Garage S3 private publication, and read-only recover-cache.
{
  hydra,
  nixpkgs,
  pkgs,
  eksFleetImage,
  eksFleetWorkerImage,
  deployEksFleet,
  load ? false,
  elastic ? false,
}:
# The service-only drill uses the external staging profile and no builder nodes.
assert !elastic || load;
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  builderPools =
    if load then (lib.importJSON ../../examples/eks-fleet/load.tfvars.json).builder_pools else null;
  # Only the controls drill opts into shared routing. The load, worker
  # loss and rescue fixtures retain their original paired histories.
  sharedEvaluation = elastic;
  eksFleet = import ../../examples/eks-fleet/manifests.nix {
    inherit lib builderPools sharedEvaluation;
  };
  nodesByPool =
    if elastic then
      [ ]
    else if load then
      lib.concatMap (n: lib.replicate builderPools.${n}.max_nodes n) (builtins.attrNames builderPools)
    else
      eksFleet.workerNames;
  builderNodes = lib.imap0 (i: pool: {
    name = "kube${toString (i + 3)}";
    zone = if lib.mod i 2 == 0 then "az-a" else "az-b";
    builder = pool;
  }) nodesByPool;
  renderSettings =
    lib.optionalString load "builderPools = (lib.importJSON ${../../examples/eks-fleet/load.tfvars.json}).builder_pools;"
    + lib.optionalString sharedEvaluation " sharedEvaluation = true;";

  capacity = import ../../examples/eks-fleet/service-capacity.nix { inherit lib; };
  fleetRef = "docker.io/library/${eksFleetImage.imageName}:${eksFleetImage.imageTag}";
  workerRef = "docker.io/library/${eksFleetWorkerImage.imageName}:${eksFleetWorkerImage.imageTag}";

  workerDockerArchive =
    pkgs.runCommand "hydra-eks-fleet-worker-docker.tar"
      {
        nativeBuildInputs = [ pkgs.skopeo ];
      }
      ''
        skopeo --tmpdir "$TMPDIR" --insecure-policy copy \
          "oci-archive:${eksFleetWorkerImage}:${eksFleetWorkerImage.imageTag}" \
          "docker-archive:$out:${workerRef}"
      '';

  tokenFile = pkgs.writeText "hydra-k3s-token" "hydra-eks-fleet-k3s-test-token";
  registryConfig = (pkgs.formats.json { }).generate "hydra-k3s-registries.json" {
    mirrors."*".endpoint = [ "http://127.0.0.1:9" ];
  };

  inherit (import ../fleet/infra.nix { inherit pkgs; })
    infra
    garagePort
    garageBucket
    garageRegion
    tlsCerts
    ;

  # Pre-render static manifests (foundation) using eksFleet directly.
  foundationManifest = (pkgs.formats.json { }).generate "foundation.json" (
    eksFleet.mkFoundation {
      image = fleetRef;
      includeBuiltInStaging = !load;
    }
  );

  manifestFile = import ../../nix/eks-renderer.nix { inherit lib; };

  # Run the operator's helper Pod, preflight and checkpoint code against
  # actual Kubernetes metadata and the seven TLS/SCRAM databases.
  installProbe = pkgs.writeShellApplication {
    name = "install-probe";
    runtimeInputs = [
      renderManifest
      pkgs.jq
      pkgs.coreutils
    ];
    text = ''
      umask 077
      STATE_DIR=/tmp/installation
      mkdir -p "$STATE_DIR"
      tmp=$STATE_DIR
      KCTL=(k3s kubectl -n hydra-fleet)
      IMAGE=${lib.escapeShellArg fleetRef}
      BINDINGS='{"region":"${garageRegion}","bucket":"${garageBucket}"}'
      SOURCES=$(cat /tmp/sources.json)
      ADOPT_LEGACY=false
      nix_eval() { render-eks-fleet-manifest "$1"; }
      PG_PRIVATE=${pkgs.lib.escapeShellArg (builtins.toJSON (import ../../examples/eks-fleet/private-postgres.nix))}
      ${builtins.readFile ../../examples/eks-fleet/helper.sh}
      ${builtins.readFile ../../examples/eks-fleet/installation.sh}
      ${lib.optionalString sharedEvaluation ''
        if [[ $1 == invalid-routing ]]; then
          nix_eval 'f.bootstrapConfig { sources = builtins.fromJSON (builtins.readFile /tmp/sources.json); }' |
            jq '.evaluationRouting = null' |
            run_helper hydra-fleet-invalid "$IMAGE" "" nonroot stdin hydra-postgres-bootstrap bootstrap-fleet-shared-v1
          exit 0
        fi
      ''}
      if [[ $1 == create-workers ]]; then
        RECEIPTS=$STATE_DIR/fleet-receipts.json
        check_worker_set
        WORKERS_JSON=$(cat /tmp/builders.json)
        apply_builders preflight
        apply_builders
        exit 0
      fi
      if [[ $1 == conflict ]]; then
        # Test create-only exclusion against an existing Pod, even after
        # a clean preflight. Never send a mutating command in this control.
        run_helper hydra-fleet-roster "$IMAGE" "" nonroot once hydra-postgres-control sources-v2 < /dev/null
        exit 0
      fi
      if [[ $1 == stage ]]; then require_unstarted_fleet; fi
      prepare_fleet
      if [[ $1 == lose-response ]]; then
        # Break only the operator response after the real writer's exit.
        # A second invocation must not issue any of the six DDL commands.
        roster_confirm() { exit 75; }
      fi
      if [[ $1 != interrupt ]]; then complete_fleet; fi
      if [[ $1 == stage ]]; then confirm_staged_fleet; fi
      if [[ $1 == repeat || $1 == change-worker || $1 == update-cold ]]; then
        WORKERS_JSON=$(cat /tmp/builders.json)
        if [[ $1 == change-worker ]]; then
          WORKERS_JSON=$(jq '(.items[] | select(.kind == "Deployment") | .spec.template.spec.nodeSelector["hydra.io/builder"]) = "foreign"' <<< "$WORKERS_JSON")
        elif [[ $1 == update-cold ]]; then
          WORKERS_JSON=$(jq '(.items[] | select(.kind == "Deployment") | .spec.template.metadata.annotations["test/update"]) = "done"' <<< "$WORKERS_JSON")
        fi
        apply_builders preflight
        apply_builders
        jq -e --argjson before "$EXPECTED_UIDS" '. == $before and length == ${toString (lib.length eksFleet.workerNames)}' <<< "$DEPLOYMENT_UIDS" >/dev/null
      fi
    '';
  };

  # Run the actual operator on kube1. No cloud client: supply the Terraform
  # output only. Use the local kubeconfig and real kubectl, with a one-shot
  # barrier *after* the read and response validation but before dispatch.
  workerCapacity =
    if load then
      lib.mapAttrs (_: pool: {
        inherit (pool) capacity_type worker_slots warm_workers;
        min_size = pool.min_nodes;
        max_size = pool.max_nodes;
      }) builderPools
    else
      {
        worker-a = {
          min_size = 0;
          capacity_type = "ON_DEMAND";
        };
        worker-b = {
          min_size = 0;
          capacity_type = "SPOT";
        };
      };
  # Only the two-slot VM driver can inject a journal fence, via a local
  # client outside Kubernetes. Never package the fixture in an image.
  faultRuntime = hydra.packages.${system}.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
  ];
  fence = pkgs.writeShellScriptBin "fence-fixture" ''
    exec ${faultRuntime}/bin/hydra-lean --run ${../fleet/Entry.lean} ${lib.getExe' pkgs.postgresql "psql"} "$@"
  '';
  replanProbe = pkgs.writeShellApplication {
    name = "replan-probe";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      umask 077
      mkdir -p /run/replan/examples/eks-fleet
      cd /run/replan
      touch examples/eks-fleet/main.tf
      export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
      tofu() {
        [[ $* == '-chdir=examples/eks-fleet output -json eks_fleet' ]] || return 1
        cat <<'JSON'
      {"cluster":"k3s","endpoint":"https://127.0.0.1:6443","vpc_id":"fixture",
       "vpc_cidr":"10.0.0.0/16","region":"${garageRegion}","repository":"example.invalid/hydra",
       "cache_bucket":"${garageBucket}","writer":"rds.hydra.internal","rds_admin_secret_arn":"fixture",
       "builder_pools":${builtins.toJSON builderPools},"worker_capacity":${builtins.toJSON workerCapacity}}
      JSON
      }
      kubectl() {
        if [[ $* == *' -c scheduler -- hydra-scheduler-postgres replan-'* || $* == *' -c scheduler -- /bin/hydra-replan-'*'-v2 '* ]]; then
          printf '%s\n' "$*" >>dispatches
          if [[ ''${DELAY_WRITE:-} == yes ]]; then
            local gate
            mkfifo gate || return 1
            exec 3<>gate
            touch ready
            read -t 75 -r gate <&3 && [[ $gate == dispatch ]] || return 1
            exec 3>&-
          fi
        fi
        command kubectl "$@"
      }
      export -f tofu kubectl
      exec ${lib.getExe deployEksFleet} --context default --state-dir "$PWD" "$@"
    '';
  };

  renderManifest = pkgs.writeShellApplication {
    name = "render-eks-fleet-manifest";
    runtimeInputs = [ pkgs.nix ];
    text = ''
      expr=$1
      exec nix --extra-experimental-features nix-command eval --impure --json --expr "
        let
          lib = import ${nixpkgs + "/lib"};
          f = import ${manifestFile} { inherit lib; ${renderSettings} };
        in $expr
      "
    '';
  };

  renderRaw = pkgs.writeShellApplication {
    name = "render-eks-fleet-raw";
    runtimeInputs = [ pkgs.nix ];
    text = ''
      expr=$1
      exec nix --extra-experimental-features nix-command eval --impure --raw --expr "
        let
          lib = import ${nixpkgs + "/lib"};
          f = import ${manifestFile} { inherit lib; ${renderSettings} };
        in $expr
      "
    '';
  };

  # Use the production renderer, HPA overlay and installer with real API
  # defaulting, not a second set of resource definitions or a fake metrics API.
  controlDriver = pkgs.writeShellApplication {
    name = "k3s-controls";
    runtimeInputs = [
      renderManifest
      pkgs.python3
    ];
    text = ''
      export HYDRA_CONTROL=${
        lib.escapeShellArg (
          builtins.toJSON {
            service_groups = {
              service-a = "az-a";
              service-b = "az-b";
            };
            control_cpu_targets = {
              gateway = 85;
              coordinator = 85;
              highs = 65;
            };
            listener_cpu_targets = {
              eval-a = 50;
              eval-b = 85;
            };
          }
        )
      }
      if [[ $1 == render ]]; then
        exec render-eks-fleet-manifest "let overlay = import ${../../examples/eks-fleet/control-scaling.nix} {
          inherit lib;
          budget = builtins.fromJSON (builtins.readFile ${../../examples/eks-fleet/control-capacity.json});
          settings = builtins.fromJSON (builtins.getEnv \"HYDRA_CONTROL\");
        }; in overlay ($2)"
      fi
      exec python3 -I -B ${../../examples/eks-fleet/control-install.py} "$1" ${../../examples/eks-fleet/control-capacity.json} k3s kubectl -n ${eksFleet.namespace}
    '';
  };

  mkK3sNode =
    {
      name,
      role,
      zone,
      builder ? null,
      memorySize,
      cores,
      diskSize,
      images,
      withNixDaemon ? false,
    }:
    { config, nodes, ... }:
    {
      networking.hosts.${nodes.infra.networking.primaryIPAddress} = [ "rds.hydra.internal" ];
      virtualisation = {
        inherit memorySize cores diskSize;
      }
      // lib.optionalAttrs withNixDaemon {
        writableStore = true;
        writableStoreUseTmpfs = false;
        additionalPaths = [
          pkgs.bash
          pkgs.coreutils
          nixpkgs
        ];
      };
      nix =
        if withNixDaemon then
          {
            enable = true;
            package = pkgs.nix;
            distributedBuilds = false;
            settings = {
              experimental-features = [
                "nix-command"
                "flakes"
              ];
              sandbox = true;
              sandbox-build-dir = "/build";
              substitute = false;
            };
          }
        else
          {
            enable = false;
          };
      systemd.tmpfiles.rules = lib.optionals withNixDaemon [
        "d /var/lib/hydra-nix 0755 root root -"
      ];
      networking.firewall = {
        allowedTCPPorts = [
          6443
          10250
        ]
        ++ lib.optionals (role == "server") [
          2379
          2380
        ];
        allowedUDPPorts = [ 8472 ];
        trustedInterfaces = [
          "cni0"
          "flannel.1"
        ];
      };
      environment.etc."rancher/k3s/registries.yaml".source = registryConfig;
      environment.systemPackages =
        lib.optionals (role == "server") [
          pkgs.jq
          pkgs.curl
          pkgs.nix
          renderManifest
          installProbe
          renderRaw
          replanProbe
        ]
        ++ lib.optional (name == "kube1" && !load) fence
        ++ lib.optional (role == "server" && elastic) controlDriver;
      services.k3s = {
        inherit tokenFile role;
        enable = true;
        clusterInit = role == "server";
        serverAddr = lib.optionalString (role != "server") "https://kube1:6443";
        nodeIP = config.networking.primaryIPAddress;
        extraFlags = [
          "--flannel-iface=eth1"
          "--disable-default-registry-endpoint"
          "--node-label=topology.kubernetes.io/zone=${zone}"
        ]
        ++ lib.optional elastic "--node-label=eks.amazonaws.com/nodegroup=service-${lib.removePrefix "az-" zone}"
        ++ lib.optionals (builder != null) [
          "--node-label=hydra.io/builder=${builder}"
          "--node-taint=hydra.io/builder=${builder}:NoSchedule"
        ];
        disable = lib.optionals (role == "server") (
          lib.optional (!elastic) "metrics-server"
          ++ [
            "servicelb"
            "traefik"
          ]
        );
        images = [ config.services.k3s.package.airgap-images ] ++ images;
      };
    };

  # Private to the NixOS test host. Keep the machine bindings in testScript;
  # the scenarios and their callbacks are ordinary Python modules.
  fixture = import ../fleet/fixture.nix { inherit pkgs; };
  driver = pkgs.linkFarm "hydra-eks-k3s-driver" {
    "build_process.py" = ./build_process.py;
    "claim_race.py" = ./claim_race.py;
    "k3s_burst.py" = ./k3s_burst.py;
    "k3s_cluster.py" = ./k3s_cluster.py;
    "k3s_controls.py" = ./k3s_controls.py;
    "k3s_driver.py" = ./k3s_driver.py;
    "k3s_load.py" = ./k3s_load.py;
    "k3s_services.py" = ./k3s_services.py;
    "retirement.py" = ./retirement.py;
    "service_budget.py" = ./service_budget.py;
  };
  inputs = fixture.inputs "hydra-eks-k3s" {
    paths = {
      bootstrapSql = ../../modules/hydra/bootstrap-rds.sql;
      tlsCa = "${tlsCerts}/ca.pem";
      python = "${pkgs.python3}/bin/python3";
      sources = ../../examples/eks-fleet/sources.py;
    }
    // lib.optionalAttrs (!elastic) {
      foundation = foundationManifest;
      inspection = ../../examples/eks-fleet/inspect-assignment.sh;
    };
    flags = {
      externalStaging = load;
      inherit sharedEvaluation;
    };
    data = {
      inherit (eksFleet) namespace;
      inherit (import ../../modules/hydra/demo.nix) evaluationArgs;
      inherit
        fleetRef
        workerRef
        garageBucket
        garageRegion
        garagePort
        ;
      builderNames = map (node: node.name) builderNodes;
    }
    // lib.optionalAttrs (!elastic) {
      inherit (eksFleet) workerNames;
      serviceCapacity = lib.importJSON ../../examples/eks-fleet/service-capacity.json;
    }
    // lib.optionalAttrs (load && !elastic) {
      inherit
        (import ../../examples/eks-fleet/pools.nix {
          inherit lib;
          pools = builderPools;
        })
        slots
        ;
    };
  };
in
(import (nixpkgs + "/nixos/lib/testing-python.nix") { inherit system; }).simpleTest {
  name = "hydra-eks-fleet-k3s${if elastic then "-controls" else lib.optionalString load "-load"}";

  nodes = {
    infra.imports = [
      infra
    ]
    ++ lib.optional load (import ../fleet/external-staging.nix { inherit pkgs tlsCerts; });

    kube1 = mkK3sNode {
      name = "kube1";
      role = "server";
      zone = "az-a";
      # Only the surviving test node has to fit every service. No
      # accelerated eviction, forced deletion or shorter HPA windows.
      memorySize = if elastic then 24576 else capacity.node.memoryMiB;
      cores = if elastic then 16 else capacity.node.vcpus;
      diskSize = 16384;
      images = [ eksFleetImage ];
      withNixDaemon = true;
    };

    kube2 = mkK3sNode {
      name = "kube2";
      role = "agent";
      zone = "az-b";
      memorySize = capacity.node.memoryMiB;
      cores = capacity.node.vcpus;
      diskSize = 16384;
      images = [ eksFleetImage ];
      withNixDaemon = true;
    };

  }
  // builtins.listToAttrs (
    map (
      args:
      lib.nameValuePair args.name (
        mkK3sNode (
          args
          // {
            role = "agent";
            memorySize = 3072;
            cores = 2;
            diskSize = 12288;
            images = [ workerDockerArchive ];
          }
        )
      )
    ) builderNodes
  );

  testScript = ''
    import sys
    from importlib import import_module

    sys.path.insert(0, "${fixture.python}")
    sys.path.insert(0, "${driver}")
    fleet_fixture = import_module("fixture")
    k3s_driver = import_module("k3s_driver")
    fleet_machines = fleet_fixture.Machines(
        nodes={"infra": infra, "kube1": kube1, "kube2": kube2, ${
          lib.concatMapStringsSep ", " (n: "\"${n.name}\": ${n.name}") builderNodes
        }},
        subtest=subtest,
        retry=retry,
    )
    fleet_fixture.run(k3s_driver.scenario, "${inputs}", machines=fleet_machines)
  '';
}
