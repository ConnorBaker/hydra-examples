{
  hydra,
  pkgs,
  workload ? null,
}:
let
  inherit (pkgs) lib;
  inherit (pkgs.stdenv.hostPlatform) system;
  inherit (hydra.lib) groupedPostgres;
  binding = lib.optionalAttrs (workload != null) { inherit workload; };
  inventory = import ../../modules/nixos/fleet-inventory.nix {
    inherit lib groupedPostgres;
    hosts = import ./hosts.nix;
    spec =
      (import ../../modules/hydra/policy.nix { inherit lib groupedPostgres workload; })
      // lib.optionalAttrs (system != "x86_64-linux") { workerSystems = [ system ]; };
    sharedEvaluation = true;
  };
  fleet = (import groupedPostgres).mkFleet (inventory.settings // { inherit lib; });
  storage = import ../fleet/infra.nix { inherit pkgs; };
  writer = "infra";
  cache = {
    bucket = storage.garageBucket;
    region = storage.garageRegion;
    endpoint = "http://infra:${toString storage.garagePort}";
    compression = "none";
  };
  applicationRole = import ../../modules/nixos/static-role.nix {
    inherit
      hydra
      inventory
      fleet
      writer
      cache
      ;
    inherit workload;
    fixtureCredentials = true;
  };
  operator = import ../../modules/ec2/static-operator.nix {
    inherit pkgs hydra workload;
    fixture = binding // {
      inherit cache writer;
      inherit (inventory) hosts endpoints staging;
      shared_evaluation = inventory.settings.sharedEvaluation;
    };
  };
  # Only public profiles leave the operator. Render from its verified installation,
  # not a worker config or a second copy of the cache and routing policy.
  settings = pkgs.writeText "fleet-settings.json" (builtins.toJSON inventory.settings);
  recovery = ''
    let
      lib = import ${pkgs.path}/lib;
      settings = builtins.fromJSON (builtins.readFile ${settings});
      fleet = (import ${groupedPostgres}).mkFleet (settings // { inherit lib; });
      record = (builtins.fromJSON (builtins.readFile /root/operator/completed.json)).record;
    in lib.genAttrs fleet.profiles (lane: fleet.recoveryConfig {
      receipt = record."receipt_''${lane}";
      inherit (record.bindings.cache) region compression;
      cacheBucket = record.bindings.cache.bucket; cacheEndpoint = record.bindings.cache.endpoint;
      trustedPublicKey = record.bindings.keys.artifact;
      directory = "/tmp/recovery-''${lane}"; receiver = "systemd-receiver";
    })
  '';
  # Disposable VM identities. Grant only the documented observer and reader roles.
  observerPassword = "observer-vm-test";
  observerGrants = ''
    CREATE ROLE hydra_observer LOGIN PASSWORD '${observerPassword}';
    \set fleet_observer hydra_observer
  ''
  + lib.concatMapStrings (
    db:
    let
      journal = lib.hasPrefix "journal_" db;
      owner = if journal then "hydra_eval_${lib.removePrefix "journal_" db}" else "hydra_control";
    in
    ''
      \connect ${db}
      \set fleet_kind ${builtins.head (lib.splitString "_" db)}
      BEGIN;
      SET LOCAL ROLE ${owner};
      GRANT CONNECT ON DATABASE ${db} TO hydra_observer;
      \i ${hydra.lib.fleetObserver}/fleet-observer.sql
      COMMIT;
    ''
  ) fleet.fleetDatabases;
  reader = storage.receiver {
    inherit writer;
    grant = hydra.lib.fleetReceiverGrants;
    databases = fleet.roleDatabases.control;
    inherit (fleet.postgres (toString ca)) pgServiceConf;
  };
  ca = pkgs.runCommand "hydra-test-ca.pem" { } "cp ${storage.tlsCerts}/ca.pem $out";
  awsEnv = {
    AWS_SHARED_CREDENTIALS_FILE = "/run/hydra-fleet/aws";
    AWS_CONFIG_FILE = "/dev/null";
    AWS_EC2_METADATA_DISABLED = "true";
  };
  common = {
    virtualisation = {
      writableStore = true;
      memorySize = 2048;
      cores = 2;
      diskSize = 6144;
    };
    nix.settings = {
      substituters = lib.mkForce [ ];
      experimental-features = [ "nix-command" ];
    };
  };
  roles = {
    control.environment.systemPackages = [
      pkgs.curl
      pkgs.jq
    ];
    # Native Iets reserves a 4 GiB MAIN_STACK even for the demo.
    evaluator.virtualisation.memorySize = lib.mkForce 6144;
    worker.systemd.services.hydra-worker.environment = awsEnv;
  };
  scripts = pkgs.linkFarm "hydra-systemd-fleet-smoke" (
    {
      "smoke.py" = ./driver.py;
      "bootstrap.py" = ../fleet/bootstrap.py;
      "runner.py" = ../../modules/hydra/runner.py;
      "assignment.py" = ../../examples/eks-fleet/assignment.py;
      "host_identity.py" = ../../modules/ec2/host_identity.py;
      "static_operator.py" = ../../modules/ec2/static_operator.py;
    }
    // lib.optionalAttrs (workload != null) {
      "workload.json" = pkgs.writeText "catalog-policy.json" (builtins.toJSON workload);
    }
  );
  inputs = (pkgs.formats.json { }).generate "systemd-fleet-inputs.json" {
    inherit system;
    applications = builtins.attrNames inventory.hosts;
    workers = inventory.endpoints.workers;
    staging_url = inventory.staging.url;
    inherit (fleet) slots;
    observer_password = observerPassword;
    inherit (storage) garagePort passwords adminPassword;
    tlsCa = "${storage.tlsCerts}/ca.pem";
  };
in
pkgs.testers.runNixOSTest {
  name = "hydra-systemd-fleet" + lib.optionalString (workload != null) "-catalog";
  nodes =
    lib.mapAttrs (name: host: {
      imports = [
        common
        (applicationRole name)
        roles.${host.role}
      ];
      services.openssh = {
        enable = true;
        settings = {
          PasswordAuthentication = false;
          KbdInteractiveAuthentication = false;
        };
      };
    }) inventory.hosts
    // {
      infra = {
        imports = [ storage.infra ];
        environment.etc."observer-grants.sql".text = observerGrants;
        environment.etc."receiver-grants.sql".text = reader.grants;
        # PostgreSQL must detect the lost controller even on an idle connection.
        services.postgresql.settings = {
          tcp_keepalives_idle = 5;
          tcp_keepalives_interval = 2;
          tcp_keepalives_count = 3;
          tcp_user_timeout = 10000;
        };
      };
      admin = {
        imports = [ common ];
        environment.etc."recovery.nix".text = recovery;
        environment.systemPackages = [
          operator
          pkgs.openssh
        ];
      };
      receiver = {
        imports = [ common ];
        virtualisation.diskImage = null;
        systemd.tmpfiles.rules = [ "d /run/hydra-fleet 0700 root root -" ];
        environment = {
          etc."hydra-receiver.conf" = {
            mode = "0400";
            text = reader.service;
          };
          variables = awsEnv;
          systemPackages = [
            hydra.packages.${system}.hydra-managed-warm-issuer-postgres
            pkgs.postgresql
          ];
        };
      };
    };
  testScript = ''
    import json, sys
    from importlib import import_module
    from pathlib import Path

    sys.path.insert(0, "${scripts}")
    guests = {vm.name: vm for vm in machines_qemu}
    assert len(guests) == len(machines_qemu)
    import_module("smoke").run(json.loads(Path("${inputs}").read_text()), guests, subtest)
  '';
}
