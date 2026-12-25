# Deliberately outside the deployment flake: the grouped pin has no listener fence.
{ hydra }:
assert builtins.elem hydra.rev [
  "6ba895d11954886390c43de3124fd38a3cda3b38"
  "b01985aeeb1ff326180a1b4903f48b1940a42fae"
];
let
  system = "x86_64-linux";
  inherit (hydra.inputs) nixpkgs;
  pkgs = nixpkgs.legacyPackages.${system};
  packages = hydra.packages.${system};
  worker = packages.hydra-evaluator-worker;
  model = import ../../../examples/eks-fleet/config.nix {
    inherit (pkgs) lib;
    sharedEvaluation = true;
  };
  setup = (pkgs.formats.json { }).generate "surge-setup.json" (
    model.setupAConfig {
      serviceFile = "/run/control.pg";
      authorityA = null;
    }
  );
  library = packages.hydra-lean-runtime.productionLibrary;
  inherit (import ../../fleet/infra.nix { inherit pkgs; }) tlsCerts;
  producer = pkgs.writeShellScriptBin "report-producer" ''
    set -eu
    source="''${!#}"
    printf '%s\n' "$source" >>/tmp/launches
    if [[ "$source" = /tmp/managed.nix ]]; then
      while [[ ! -f /tmp/first ]]; do ${pkgs.coreutils}/bin/sleep 0.1; done
    fi
    printf '%s\n' '{"attrPath":["ci","job"],"drvPath":"/nix/store/11111111111111111111111111111111-surge.drv","outputs":{"out":null}}'
    while [[ ! -f /tmp/released ]]; do ${pkgs.coreutils}/bin/sleep 0.1; done
  '';
  image = pkgs.dockerTools.buildLayeredImage {
    name = "hydra-drain-fixture";
    tag = builtins.substring 0 12 hydra.rev;
    contents = [
      (pkgs.buildEnv {
        name = "surge-test-root";
        paths = [
          worker
          pkgs.coreutils
          producer
        ];
        pathsToLink = [ "/bin" ];
      })
    ];
    config.Env = [
      "PATH=/bin"
      "HOME=/tmp"
    ];
  };
  probe = pkgs.writeShellScriptBin "probe" ''
    exec ${library}/bin/hydra-lean -DwarningAsError=true --run ${./Client.lean} "$@"
  '';
  private = (pkgs.formats.json { }).generate "pg-initializer.json" (
    import ../../../examples/eks-fleet/private-postgres.nix
  );
  proxy =
    name: port:
    let
      route = pkgs.writeText "listener-proxy-${name}.conf" ''
        global
          stats socket /run/listeners-${name}.sock mode 600 level admin
        defaults
          mode tcp
          timeout connect 2s
          timeout client 1h
          timeout server 1h
        listen listeners
          bind 127.0.0.1:${toString port}
          balance roundrobin
          default-server check inter 1s fall 2 rise 1
          server left 127.0.0.1:20062
          server right 127.0.0.1:20063
          server surge 127.0.0.1:20064 disabled
      '';
    in
    {
      Type = "exec";
      Restart = "no";
      ExecStart = "${pkgs.haproxy}/bin/haproxy -db -f ${route}";
    };
  localService = port: {
    serviceConfig = {
      User = "surge";
      Type = "exec";
      Restart = "no";
      PrivateTmp = port != 20060;
      NoNewPrivileges = true;
      ExecStart = "${pkgs.lib.getExe worker} --serve-postgres /run/postgres/local.json 127.0.0.1:${toString port}";
    };
  };
  driver = pkgs.writeShellApplication {
    name = "pool-test";
    runtimeInputs = [
      probe
      worker
      pkgs.python3
      pkgs.kubectl
      pkgs.postgresql
      producer
    ];
    text = ''
      export MODEL=${setup}
      export SETUP=${pkgs.lib.getExe packages.hydra-managed-warm-setup-postgres}
      export RECONCILER=${pkgs.lib.getExe packages.hydra-evaluation-reconciler-postgres}
      export GATEWAY=${pkgs.lib.getExe packages.hydra-lean-runtime.components.hydra-web-gateway}
      export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
      export PYTHONPATH=${
        pkgs.linkFarm "pool-python" {
          "host_identity.py" = ../../../modules/ec2/host_identity.py;
          "static_operator.py" = ../../../modules/ec2/static_operator.py;
          "listener_pool.py" = ../../../modules/evaluator-surge/listener_pool.py;
          "settlement.py" = ../../fleet/settlement.py;
          "charged.py" = ./charged.py;
          "proxy_trial.py" = ./proxy_trial.py;
          "listener_service.py" = ../../../modules/evaluator-surge/listener_service.py;
          "service_trial.py" = ./service_trial.py;
          "listener_drain.py" = ../../../modules/evaluator-surge/listener_drain.py;
          "evaluator_surge.py" = ../../../modules/evaluator-surge/evaluator_surge.py;
        }
      }
      exec python3 -B -u ${./exercise.py} "docker.io/library/${image.imageName}:${image.imageTag}" ${private} "$@"
    '';
  };
in
(import (nixpkgs + "/nixos/lib/testing-python.nix") { inherit system; }).simpleTest {
  name = "hydra-evaluator-surge";
  nodes.cluster = { config, lib, ... }: {
    virtualisation = {
      memorySize = 8192;
      cores = 6;
      diskSize = 12288;
    };
    nix.enable = false;
    networking.firewall.trustedInterfaces = [
      "cni0"
      "flannel.1"
    ];
    networking.firewall.allowedTCPPorts = [
      6443
      10250
      5432
    ];
    services.k3s = {
      enable = true;
      role = "server";
      nodeIP = config.networking.primaryIPAddress;
      extraFlags = [
        "--flannel-iface=eth1"
        "--disable-default-registry-endpoint"
      ];
      disable = [
        "servicelb"
        "traefik"
        "metrics-server"
      ];
      images = [
        config.services.k3s.package.airgap-images
        image
      ];
    };
    services.postgresql = {
      enable = true;
      package = pkgs.postgresql;
      enableTCPIP = true;
      initialScript = pkgs.writeText "isolated-surge.sql" ''
        CREATE ROLE evaluator LOGIN PASSWORD 'only-in-this-guest';
        CREATE DATABASE shared OWNER evaluator;
        CREATE ROLE control LOGIN PASSWORD 'guest-control-only';
        CREATE DATABASE source_a OWNER control;
        CREATE DATABASE ledger_a OWNER control;
        CREATE DATABASE managed OWNER control;
      '';
      settings = {
        ssl = "on";
        ssl_cert_file = "${tlsCerts}/server.crt";
        ssl_key_file = "/var/lib/postgresql/test.key";
      };
      authentication = lib.mkForce ''
        local all postgres peer
        hostssl source_a,ledger_a,managed control 0.0.0.0/0 scram-sha-256
        hostssl shared evaluator 0.0.0.0/0 scram-sha-256
      '';
    };
    systemd.services.postgresql.preStart = lib.mkBefore ''
      install -m 600 ${tlsCerts}/server.key /var/lib/postgresql/test.key
    '';
    environment.systemPackages = [ driver ];
    users.groups.surge = { };
    users.users.surge = {
      isSystemUser = true;
      group = "surge";
    };
    systemd.services = {
      hydra-evaluator-surge-local = localService 20060;
      hydra-evaluator-floor-left = localService 20062;
      hydra-evaluator-floor-right = localService 20063;
      hydra-evaluator-surge-slot = localService 20064;
      listener-proxy-a.serviceConfig = proxy "a" 20060;
      listener-proxy-b.serviceConfig = proxy "b" 20065;
      listener-proxy-c.serviceConfig = proxy "c" 20066;
    };
  };
  testScript = { nodes, ... }: ''
    from datetime import timedelta
    cluster.start()
    cluster.wait_for_unit('postgresql.service')
    cluster.wait_for_unit('k3s.service')
    cluster.wait_until_succeeds('k3s kubectl wait node/cluster --for=condition=Ready --timeout=5s', timeout=timedelta(seconds=180))
    print(cluster.succeed('pool-test ${nodes.cluster.networking.primaryIPAddress} ${tlsCerts}/ca.pem', timeout=timedelta(seconds=540)))
  '';
}
