{
  hydra,
  pkgs,
  losePeer ? false,
  patroni ? false,
  boundaries ? false,
  capacity ? false,
  fullRoster ? false,
  sharedEvaluation ? capacity,
  failure ? null,
}:
let
  inherit (pkgs) lib;
  groupedPostgres = ../../modules/hydra/grouped;
  packages = hydra.packages.${pkgs.stdenv.hostPlatform.system};
  pooled = capacity || fullRoster;
  roles =
    import ./hosts.nix
    // lib.optionalAttrs pooled {
      spare = {
        role = "control";
        az = "zone-1";
      };
      evaluator3 = {
        role = "evaluator";
        lane = "a";
        az = "zone-2";
      };
      evaluator4 = {
        role = "evaluator";
        lane = "b";
        az = "zone-1";
      };
    };
  ssm = import ./ssm.nix { inherit pkgs roles; };
  elasticHosts = lib.mapAttrs (
    _: host:
    host
    // {
      ip = "10.42.0.${builtins.substring 18 1 host.instance_id}";
      root_volume = "vol-${lib.removePrefix "i-" host.instance_id}";
    }
  ) ssm.hosts;
  inventory = import ../../modules/nixos/fleet-inventory.nix {
    inherit lib groupedPostgres sharedEvaluation;
    hosts =
      if capacity then
        elasticHosts
      else if losePeer then
        ssm.hosts
      else
        roles;
    # Use a fresh installation for the parallel journal drill. Never
    # rewrite the profile or committed bytes of the ordinary demo.
    spec =
      demo
      // lib.optionalAttrs losePeer {
        evaluationArgs = [
          "--impure"
          "--workers"
          "2"
          "--force-recurse"
          "--eval-store"
          "daemon"
          "--deterministic-reports"
        ];
      };
  };
  inherit (inventory) settings;
  fleet = (import groupedPostgres).mkFleet (settings // { inherit lib; });
  lean = packages.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
  ];
  tools = pkgs.writeShellScriptBin "gate" ''
    exec ${lean}/bin/hydra-lean --run ${./Gate.lean} ${pkgs.postgresql}/bin/psql "$@"
  '';
  # Keep the unpatched executable for a volatile-output comparison.
  iets = hydra.inputs.iets.packages.${pkgs.stdenv.hostPlatform.system}.default;
  demo = import ../../modules/hydra/demo.nix;
  inherit (demo) evaluationArgs legacyEvaluationArgs;
  options = pkgs.writeText "fleet-options.json" (builtins.toJSON settings);
  render = pkgs.writeShellScriptBin "render" ''
    exec ${pkgs.nix}/bin/nix-instantiate --eval --strict --json --expr "
      let settings = builtins.fromJSON (builtins.readFile ${options});
          cfg = (import ${groupedPostgres}).mkFleet (settings // { lib = import ${pkgs.path}/lib; });
          args = builtins.fromJSON (builtins.readFile /tmp/args.json);
      in cfg.$1 args"
  '';
  storage = import ../fleet/infra.nix { inherit pkgs; };
  writer = if patroni then storage.writer else "infra";
  inherit (storage)
    infra
    garagePort
    garageBucket
    garageRegion
    tlsCerts
    passwords
    ;
  # Run the read-only installer query as the local database operator on
  # infra. Do not give either controller access to the evaluator journals.
  observe = pkgs.writeShellScriptBin "observe-fleet" ''
    export PATH=${
      lib.makeBinPath [
        pkgs.postgresql
        pkgs.jq
      ]
    }:$PATH
    export PGSERVICEFILE=${
      pkgs.writeText "observer.conf" (
        lib.concatMapStrings (db: "[${db}]\ndbname=${db}\n") fleet.fleetDatabases
      )
    }
    ${builtins.readFile ../../modules/hydra/observe.sh}
  '';
  ca = pkgs.runCommand "hydra-test-ca.pem" { } "cp ${tlsCerts}/ca.pem $out";
  cachePort = if boundaries then garagePort + 5 else garagePort;
  cache = {
    bucket = garageBucket;
    region = garageRegion;
    endpoint = "http://infra:${toString cachePort}";
    compression = "none";
  };
  fixture = lib.optionalAttrs sharedEvaluation { shared_evaluation = true; } // {
    inherit cache writer;
    inherit (inventory) hosts endpoints staging;
  };
  operator = import ../../modules/ec2/static-operator.nix { inherit pkgs fixture; };
  applicationRole = import ../../modules/nixos/static-role.nix {
    inherit hydra inventory fleet;
    inherit writer;
    localWriterProxy = patroni;
    fixtureCredentials = !capacity;
    fixtureJobs = [
      "interrupted"
      "resumed"
    ]
    ++ lib.optional losePeer "delayed";
    inherit cache;
  };
  # A separate observer, not a controller with a different AWS key. As
  # with the other test passwords this value is only for disposable VMs.
  receiverPassword = "receiver-vm-test";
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
  awsEnv = {
    AWS_SHARED_CREDENTIALS_FILE = "/run/hydra-fleet/aws";
    AWS_CONFIG_FILE = "/dev/null";
    AWS_EC2_METADATA_DISABLED = "true";
  };
  worker = {
    # The Nix database and the overlay upper must have the same lifetime.
    # Retaining /nix/var while losing RAM-backed store files leaves stale
    # registrations on the second cold start. EC2 keeps both on EBS.
    virtualisation = if capacity then { writableStoreUseTmpfs = false; } else { diskImage = null; };
    systemd.services.hydra-worker.environment = awsEnv;
  };
  evaluator = {
    virtualisation = {
      # Explicit controls even when one executable is not the installed one.
      additionalPaths = [
        packages.hydra-iets
        iets
      ];
      diskImage = "./evaluator.qcow2";
      # Native Iets reserves a 4 GiB MAIN_STACK even on tiny evaluations.
      memorySize = lib.mkForce 6144;
    };
  };
  # Exercise the real Lambda delivery function and batch handler against
  # the local gateway. No AWS runtime or queue emulation is involved.
  delivery = (import ./delivery.nix { inherit pkgs; }).deliver;
  control = {
    imports =
      lib.optionals pooled [
        ../../modules/ec2/ingress.nix
        ({ name, ... }: {
          imports = [ (import ../../modules/ec2/service-pool.nix { inherit name inventory; }) ];
        })
        ({ nodes, ... }: {
          imports = [
            (import ../../modules/ec2/evaluator-pool.nix {
              inherit inventory;
              addresses = lib.mapAttrs (name: _: nodes.${name}.networking.primaryIPAddress) inventory.hosts;
            })
          ];
        })
      ]
      ++ lib.optionals capacity [
        ../../modules/ec2/gate.nix
        { environment.systemPackages = [ pkgs.iptables ]; }
      ];
    # Explicit name so the driver can discard only this VM's stopped disk.
    virtualisation.diskImage = "./controller.qcow2";
    # Save the entire multi-line JSON result of the latest oneshot in the
    # test driver, without accidentally reading an earlier invocation.
    systemd.tmpfiles.rules = [ "d /var/lib/hydra-stop-probes 0700 hydra-fleet hydra-fleet -" ];
    systemd.services = {
      hydra-host-group.serviceConfig.StandardOutput = "truncate:/run/host-pass.json";
    }
    // lib.genAttrs [ "hydra-scheduler" "hydra-reconcile-a" "hydra-reconcile-b" ] (unit: {
      # No change to ordering, signalling or the normal kill deadline.
      # Record even unsuccessful stops; the driver checks after reboot.
      serviceConfig.ReadWritePaths = [ "/var/lib/hydra-stop-probes" ];
      postStop = ''
        route=absent
        if ${pkgs.iproute2}/bin/ip -4 -o addr show dev eth1 scope global | ${pkgs.gnugrep}/bin/grep -q ' inet '; then
          route=present
        fi
        echo "$INVOCATION_ID $SERVICE_RESULT $route" >> /var/lib/hydra-stop-probes/${unit}
      '';
    });
    environment.systemPackages = [
      tools
      delivery
      render
      pkgs.curl
      pkgs.jq
    ]
    ++ lib.optional fullRoster pkgs.iproute2;
  };
in
assert !boundaries || patroni;
assert
  !fullRoster
  || (sharedEvaluation && patroni && !capacity && !losePeer && !boundaries && failure == null);
# Only the capacity and independent writer drills consume shared histories.
assert !capacity || (sharedEvaluation && !patroni);
assert !sharedEvaluation || capacity || (patroni && !boundaries && !losePeer && failure == null);
# Extra isolated drills are private imports.
assert
  failure == null
  || (
    builtins.elem failure [
      "controller"
      "worker"
      "producer"
      "writer"
      "supervisor"
    ]
    && !losePeer
    && !boundaries
    && patroni == (failure == "writer")
    && capacity == (failure == "supervisor")
  );
pkgs.testers.runNixOSTest (
  { nodes, ... }:
  let
    cluster = import ../fleet/patroni.nix {
      inherit hydra pkgs nodes;
      # Preserve the test hosts' DNS names. The grouped pg_hba module calls
      # the two controllers control1 (bootstrap route) and control2.
      clients = lib.mapAttrs' (
        host: role:
        lib.nameValuePair (
          {
            control = "control1";
            peer = "control2";
          }
          .${host} or host
        ) (role // { ip = nodes.${host}.networking.primaryIPAddress; })
      ) (inventory.hosts // { receiver.role = "receiver"; });
    };
    proxies = lib.optional patroni cluster.proxy;
    bridge = import ../fleet/fixture.nix { inherit pkgs; };
    # Package only the host-side scenario modules. Guest helpers and the
    # standalone installer tests do not belong on the driver's import path.
    driver = pkgs.linkFarm "hydra-systemd-fleet-driver" {
      "systemd_fleet/__init__.py" = ./__init__.py;
      "systemd_fleet/boot.py" = ./boot.py;
      "systemd_fleet/capacity.py" = ./capacity.py;
      "systemd_fleet/isolated.py" = ./isolated.py;
      "systemd_fleet/worker_loss.py" = ./worker_loss.py;
      "systemd_fleet/driver.py" = ./driver.py;
      "systemd_fleet/evidence.py" = ./evidence.py;
      "systemd_fleet/promotion.py" = ./promotion.py;
      "systemd_fleet/receiver.py" = ./receiver.py;
      "systemd_fleet/recovery.py" = ./recovery.py;
      "systemd_fleet/replacement.py" = ./replacement.py;
      "systemd_fleet/restore.py" = ./restore.py;
      "systemd_fleet/retirement.py" = ./retirement.py;
      "systemd_fleet/roster_stop.py" = ./roster_stop.py;
      "systemd_fleet/setup.py" = ./setup.py;
      "systemd_fleet/unused.py" = ./unused.py;
    };
    inputs = bridge.inputs "hydra-systemd-fleet" {
      paths = {
        tls_ca = "${tlsCerts}/ca.pem";
        iets = "${iets}/bin/iets";
        parallel_iets = "${packages.hydra-iets}/bin/iets";
      };
      flags = {
        inherit capacity boundaries patroni;
        lose_peer = losePeer;
        shared_evaluation = sharedEvaluation;
        full_roster = fullRoster;
      };
      data = {
        inherit failure;
        garage_bucket = garageBucket;
        garage_region = garageRegion;
        garage_port = cachePort;
        queue = builtins.fromJSON (builtins.readFile ../../examples/managed-ec2/queue-policy.json);
        rds_host = writer;
        admin_pw = "admin-pass-k3s-01";
        ctrl_pw = passwords.control;
        work_pw = passwords.worker;
        eval_a_pw = passwords.eval-a;
        eval_b_pw = passwords.eval-b;
        observer_grants = builtins.readFile ../../modules/ec2/grant-observer.sql;
        audit_grants = builtins.readFile ../../modules/ec2/grant-release-audit.sql;
        retirement_grants = builtins.readFile ../../modules/ec2/grant-retirement-audit.sql;
        delivery_grants = builtins.readFile ../../modules/ec2/grant-settlement-audit.sql;
        bootstrap_sql = builtins.readFile ../../modules/hydra/bootstrap-rds.sql;
        ssm_ids = lib.optionalAttrs (losePeer || capacity) (
          lib.mapAttrs (_: h: h.instance_id) inventory.hosts
        );
        staging_url = inventory.staging.url;
        staging_port = inventory.staging.port;
        receiver_password = receiverPassword;
        receiver_databases = fleet.roleDatabases.control;
        inherit (settings) endpoints;
        inherit (fleet) slots;
        evaluation_args = evaluationArgs;
        legacy_args = legacyEvaluationArgs;
        db_addresses = lib.optionalAttrs patroni cluster.addresses;
      };
    };
  in
  {
    name = "hydra-systemd-fleet${lib.optionalString capacity "-capacity"}${lib.optionalString losePeer "-peer-loss"}${lib.optionalString patroni "-patroni"}${
      lib.optionalString (patroni && sharedEvaluation) "-shared"
    }${lib.optionalString fullRoster "-full-roster"}${lib.optionalString boundaries "-boundaries"}${
      lib.optionalString (failure != null) "-isolated-${failure}"
    }";
    nodes =
      lib.mapAttrs (name: host: {
        # A real release change only in the existing peer-loss variant.
        specialisation = lib.optionalAttrs (losePeer && name == "control") {
          cadence.configuration.hydraExamples.controllerIntervalMs = 1700;
        };
        imports = [
          common
          {
            services.openssh = {
              enable = true;
              settings = {
                PasswordAuthentication = false;
                KbdInteractiveAuthentication = false;
              };
            };
          }
          (applicationRole name)
          { inherit control evaluator worker; }.${host.role}
        ]
        ++ proxies;
      }) inventory.hosts
      // lib.optionalAttrs patroni (
        lib.mapAttrs (_: db: {
          imports = [ db ];
          environment.systemPackages = [ observe ];
        }) cluster.nodes
      )
      // lib.optionalAttrs capacity {
        standby = {
          imports = [
            common
            (import ./capacity.nix {
              inherit pkgs fixture;
              inherit (inventory) hosts;
            })
          ];
          virtualisation.diskImage = null;
          services.openssh.enable = true;
        };
      }
      // {
        admin = {
          imports = [
            common
          ]
          ++ lib.optional capacity (
            import ./capacity.nix {
              inherit pkgs fixture;
              inherit (inventory) hosts;
            }
          );
          virtualisation.diskImage = null;
          networking.hosts = lib.optionalAttrs patroni { "127.0.0.1" = [ writer ]; };
          environment.systemPackages = [
            operator
            pkgs.postgresql
            pkgs.openssh
          ]
          ++ lib.optionals losePeer [
            (ssm.cli fixture)
            ssm.provider
          ];
        };
        receiver = {
          virtualisation.diskImage = null;
          imports = [ common ] ++ proxies;
          systemd.tmpfiles.rules = [ "d /run/hydra-fleet 0755 root root -" ];
          environment = {
            etc."hydra-receiver.conf" = {
              mode = "0400";
              text = (fleet.postgres (toString ca)).pgServiceConf {
                inherit writer;
                user = "hydra_receiver";
                databases = fleet.roleDatabases.control;
                password = receiverPassword;
              };
            };
            variables = awsEnv;
            systemPackages = [
              packages.hydra-managed-warm-issuer-postgres
              pkgs.postgresql
            ];
          };
        };
        infra =
          if patroni then
            {
              imports = [
                common
                storage.garage
              ];
              environment.systemPackages = [ pkgs.garage_2 ];
              networking.firewall.allowedTCPPorts = lib.optional boundaries cachePort;
              systemd.services.cache-relay = lib.mkIf boundaries {
                wantedBy = [ "multi-user.target" ];
                after = [ "garage.service" ];
                serviceConfig = {
                  DynamicUser = true;
                  RuntimeDirectory = "cache-faults";
                  ExecStart = "${pkgs.python3}/bin/python3 ${./cache_relay.py} ${toString cachePort} ${toString garagePort}";
                };
              };
            }
          else
            {
              imports = [ infra ];
              environment.systemPackages = [
                pkgs.garage_2
                observe
              ]
              ++ lib.optional losePeer ssm.scaleIn;
              # A partition can strand a PostgreSQL transaction. Bound TCP failure
              # detection independently of the durable charge (which must survive).
              services.postgresql.settings = {
                tcp_keepalives_idle = 5;
                tcp_keepalives_interval = 2;
                tcp_keepalives_count = 3;
                tcp_user_timeout = 10000;
              }
              // lib.optionalAttrs losePeer {
                shared_preload_libraries = "pg_stat_statements";
              };
            };
      };
    # The only variant-dependent Python bindings are the extra guest handles.
    testScript = ''
      import sys
      from importlib import import_module

      sys.path.insert(0, "${bridge.python}")
      sys.path.insert(0, "${driver}")
      fixture = import_module("fixture")
      fleet_driver = import_module("systemd_fleet.driver")
      fixture.run(
          fleet_driver.scenario, "${inputs}",
          machines=fixture.Machines(
              nodes={
                  "admin": admin, "infra": infra, "receiver": receiver, "control": control, "peer": peer,
                  "evaluator1": evaluator1, "evaluator2": evaluator2,
                  "worker1": worker1, "worker2": worker2,
                  ${lib.optionalString patroni ''"db1": db1, "db2": db2, "db3": db3,''}
                  ${lib.optionalString pooled ''"spare": spare, "evaluator3": evaluator3, "evaluator4": evaluator4,''}
                  ${lib.optionalString capacity ''"standby": standby,''}
              },
              subtest=subtest,
              retry=retry,
          ),
      )
    '';
  }
)
