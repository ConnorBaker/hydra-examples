# One air-gapped deployment: service nodes share their own daemon with
# staging and evaluators, isolated builder nodes have no host daemon.
{
  pkgs,
  hydra,
  eksFleet,
  eksFleetImage,
  eksFleetWorkerImage,
  deployEksFleet,
}:
let
  inherit (pkgs) lib;
  storage = import ../fleet/infra.nix { inherit pkgs; };
  inherit (storage)
    garagePort
    garageBucket
    garageRegion
    tlsCerts
    writer
    passwords
    ;
  reader = storage.receiver {
    inherit writer;
    grant = hydra.lib.fleetReceiverGrants;
    databases = lib.filter (n: !(lib.hasPrefix "journal_" n)) eksFleet.fleetDatabases;
    inherit (eksFleet) pgServiceConf;
  };
  capacity = (lib.importJSON ../../examples/eks-fleet/service-capacity.json).node;
  imageRef = image: "docker.io/library/${image.imageName}:${image.imageTag}";
  workerRef = imageRef eksFleetWorkerImage;
  fleetRef = imageRef eksFleetImage;
  workerArchive =
    pkgs.runCommand "hydra-eks-fleet-worker-docker.tar" { nativeBuildInputs = [ pkgs.skopeo ]; }
      ''
        skopeo --tmpdir "$TMPDIR" --insecure-policy copy \
          "oci-archive:${eksFleetWorkerImage}:${eksFleetWorkerImage.imageTag}" \
          "docker-archive:$out:${workerRef}"
      '';

  # Use the operator's packaged helpers with local PostgreSQL and Garage
  # instead of RDS and IAM. No Terraform, cloud calls or downloaded charts.
  installProbe = pkgs.writeShellApplication {
    name = "install-probe";
    runtimeInputs = with pkgs; [
      coreutils
      jq
      nix
      python3
      kubernetes-helm
    ];
    inherit (deployEksFleet) extraShellCheckFlags;
    runtimeEnv = {
      IMAGE = fleetRef;
      WORKER_IMAGE = workerRef;
      WRITER = writer;
      RECEIVER_CONF = pkgs.writeText "guest-receiver.conf" reader.service;
      TLS_CA = "${tlsCerts}/ca.pem";
    };
    text =
      deployEksFleet.eksBindings
      + ''
        readonly CACHE=${
          lib.escapeShellArg (
            builtins.toJSON {
              cacheBucket = garageBucket;
              region = garageRegion;
              cacheEndpoint = "http://infra:${toString garagePort}";
              compression = "none";
            }
          )
        }
      ''
      + builtins.readFile ./install-probe.sh;
  };

  tokenFile = pkgs.writeText "hydra-k3s-token" "hydra-eks-fleet-k3s-test-token";
  registries = (pkgs.formats.json { }).generate "hydra-k3s-registries.json" {
    mirrors."*".endpoint = [ "http://127.0.0.1:9" ];
  };
  node =
    {
      zone,
      server ? false,
      builder ? null,
    }:
    { config, nodes, ... }:
    let
      service = builder == null;
    in
    {
      networking.hosts.${nodes.infra.networking.primaryIPAddress} = [ writer ];
      virtualisation = {
        memorySize = if service then capacity.memoryMiB else 3072;
        cores = if service then capacity.vcpus else 2;
        diskSize = if service then 16384 else 12288;
      }
      // lib.optionalAttrs service {
        writableStore = true;
        writableStoreUseTmpfs = false;
        additionalPaths = [
          pkgs.bash
          pkgs.coreutils
        ];
      };
      nix = {
        enable = service;
      }
      // lib.optionalAttrs service {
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
      };
      systemd.tmpfiles.rules = lib.optional service "d /var/lib/hydra-nix 0755 root root -";
      networking.firewall = {
        allowedTCPPorts = [
          6443
          10250
        ]
        ++ lib.optionals server [
          2379
          2380
        ];
        allowedUDPPorts = [ 8472 ];
        trustedInterfaces = [
          "cni0"
          "flannel.1"
        ];
      };
      environment.etc."rancher/k3s/registries.yaml".source = registries;
      environment.systemPackages = lib.optionals server [
        installProbe
        pkgs.jq
      ];
      services.k3s = {
        inherit tokenFile;
        enable = true;
        role = if server then "server" else "agent";
        clusterInit = server;
        serverAddr = lib.optionalString (!server) "https://kube1:6443";
        nodeIP = config.networking.primaryIPAddress;
        extraFlags = [
          "--flannel-iface=eth1"
          "--disable-default-registry-endpoint"
          "--node-label=topology.kubernetes.io/zone=${zone}"
        ]
        ++ lib.optionals (!service) [
          "--node-label=hydra.io/builder=${builder}"
          "--node-taint=hydra.io/builder=${builder}:NoSchedule"
        ];
        disable = lib.optionals server [
          "metrics-server"
          "servicelb"
          "traefik"
        ];
        images = [
          config.services.k3s.package.airgap-images
          (if service then eksFleetImage else workerArchive)
        ];
      };
    };

  scripts = pkgs.linkFarm "hydra-eks-smoke" {
    "smoke.py" = ./k3s_driver.py;
    "bootstrap.py" = ../fleet/bootstrap.py;
    "runner.py" = ../../modules/hydra/runner.py;
  };
  inputs = (pkgs.formats.json { }).generate "eks-inputs.json" {
    inherit
      writer
      passwords
      garagePort
      fleetRef
      workerRef
      ;
    tlsCa = "${tlsCerts}/ca.pem";
    bootstrapSql = deployEksFleet.bootstrap;
  };
in
pkgs.testers.runNixOSTest {
  name = "hydra-eks-fleet-k3s";
  nodes = {
    infra = {
      imports = [ storage.infra ];
      environment.etc."receiver-grants.sql".text = reader.grants;
    };
    kube1 = node {
      zone = "az-a";
      server = true;
    };
    kube2 = node { zone = "az-b"; };
    kube3 = node {
      zone = "az-a";
      builder = "worker-a";
    };
    kube4 = node {
      zone = "az-b";
      builder = "worker-b";
    };
  };
  testScript = ''
    import json, sys
    from importlib import import_module
    from pathlib import Path

    sys.path.insert(0, "${scripts}")
    guests = {vm.name: vm for vm in machines_qemu}
    assert len(guests) == len(machines_qemu)
    import_module("smoke").run(json.loads(Path("${inputs}").read_text()), guests, subtest, retry)
  '';
}
