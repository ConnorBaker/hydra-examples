# A small, independent writer-routing test. This is not the application VM
# suite: exercise journal provisioning and SQL durability, not completion.
{ hydra, pkgs }:
let
  inherit (pkgs) lib;
  inherit (hydra.lib) groupedPostgres;
  inherit (import ../fleet/infra.nix { inherit pkgs; }) writer tlsCerts;
  # Provision and reopen journals through the same evaluator used by the hosts.
  system = pkgs.stdenv.hostPlatform.system;
  inventory = import ../../modules/nixos/fleet-inventory.nix {
    inherit lib groupedPostgres;
    hosts = import ../systemd-fleet/hosts.nix;
  };
  fleet = (import groupedPostgres).mkFleet (inventory.settings // { inherit lib; });
  postgres = fleet.postgres "${tlsCerts}/ca.pem";
  journalFiles = lib.genAttrs fleet.profiles (lane: {
    config = pkgs.writeText "journal-${lane}.json" (
      builtins.toJSON (
        fleet.evaluatorConfig {
          journalService = "journal_${lane}";
          sources = lib.genAttrs fleet.profiles (profile: {
            source = toString (hydra.lib.groupedJob { inherit pkgs; } profile);
            inherit (inventory.settings.spec) evaluationArgs;
          });
          psql = "${pkgs.postgresql}/bin/psql";
          iets = "${hydra.packages.${system}.hydra-iets}/bin/iets";
        }
      )
    );
    # Disposable passwords match the bootstrap probe on control1.
    services = pkgs.writeText "journal-${lane}.conf" (
      postgres.roleServiceConf {
        inherit writer;
        localWriterProxy = true;
        role = "eval-${lane}";
        password = "eval-${lane}-password";
      }
    );
  });
in
pkgs.testers.runNixOSTest (
  { nodes, ... }:
  let
    member = role: name: {
      inherit role;
      ip = nodes.${name}.networking.primaryIPAddress;
    };
    cluster = import ../fleet/patroni.nix {
      inherit
        hydra
        pkgs
        nodes
        clients
        ;
    };
    clients = lib.genAttrs [ "control1" "control2" ] (member "control") // {
      worker = member "worker" "worker";
    };
    operator = import ../../modules/ec2/static-operator.nix {
      inherit pkgs;
      inherit (hydra.lib) fleetObserver fleetBootstrap;
      fleetObserve = hydra.packages.${pkgs.stdenv.hostPlatform.system}.hydra-fleet-observe;
      fixture = {
        inherit writer;
        hosts = clients;
      };
    };
    client = name: _: {
      imports = [ cluster.proxy ];
      # The evaluator reserves a 1 GiB Lean thread stack for journal setup.
      virtualisation.memorySize = if name == "control1" then 2048 else 1024;
      environment = {
        systemPackages = [
          pkgs.postgresql
          pkgs.curl
        ]
        ++ lib.optionals (name == "control1") [
          operator
          pkgs.jq
          hydra.packages.${system}.hydra-evaluator-worker
        ];
        etc = lib.optionalAttrs (name == "control1") (
          lib.mapAttrs' (
            lane: files:
            lib.nameValuePair "journal-${lane}" {
              source = pkgs.linkFarm "journal-${lane}" files;
            }
          ) journalFiles
          // lib.genAttrs [ "bounded" "original" ] (profile: {
            text = postgres.roleServiceConf {
              inherit writer;
              role = "control";
              password = "control-password";
              localWriterProxy = profile == "bounded";
              detectSilentPeer = true;
            };
          })
        );
        variables = {
          PGHOST = writer;
          PGSSLMODE = "verify-full";
          PGSSLROOTCERT = "${tlsCerts}/ca.pem";
          PGCONNECT_TIMEOUT = "3";
          PGOPTIONS = "-c statement_timeout=15000";
        };
      };
    };
  in
  {
    name = "hydra-grouped-patroni";
    # Access the pinned read-only predicate for comparison in this test
    # only. Do not change the real Patroni hook or expose it to clients.
    nodes =
      (lib.mapAttrs (_: member: { config, ... }: {
        imports = [ member ];
        environment.etc."test-replay-check".source =
          config.services.patroni.settings.postgresql.pre_promote;
      }) cluster.nodes)
      // lib.mapAttrs client clients;
    testScript = ''
      import sys
      from importlib import import_module

      sys.path.insert(0, "${
        pkgs.linkFarm "hydra-database-drills" {
          "database_drills.py" = ./database_drills.py;
          "patroni.py" = ../fleet/patroni.py;
        }
      }")
      import_module("database_drills").run(
          start_all=start_all, subtest=subtest,
          control1=control1, control2=control2, worker=worker,
          db_nodes={node.name: node for node in (db1, db2, db3)},
          db_addresses=${builtins.toJSON cluster.addresses},
      )
    '';
  }
)
