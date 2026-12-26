{
  hydra,
  pkgs,
  losePeer ? false,
  patroni ? false,
  boundaries ? false,
  capacity ? false,
}:
let
  inherit (pkgs) lib;
  packages = hydra.packages.${pkgs.stdenv.hostPlatform.system};
  roles =
    import ./hosts.nix
    // lib.optionalAttrs capacity {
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
    inherit lib;
    sharedEvaluation = capacity;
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
  fleet = import ../../modules/hydra (settings // { inherit lib; });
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
          cfg = import ${../../modules/hydra} (settings // { lib = import ${pkgs.path}/lib; });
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
  fixture = lib.optionalAttrs capacity { shared_evaluation = true; } // {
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
  delivery = pkgs.writeScriptBin "deliver" ''
    #!${pkgs.python3}/bin/python3
    import json, os, sys
    sys.path.insert(0, "${../../examples/managed-ec2/lambda}")
    import trigger
    os.environ["TRIGGER_URL"] = "http://localhost:8080" + sys.argv[1]
    records = json.loads(sys.argv[2])
    if isinstance(records, list):
        # Observe each original delivery independently of handler output:
        # an empty failure list alone cannot distinguish success from a skip.
        outcomes = []
        original = trigger.deliver
        def observe_delivery(record, url):
            try:
                receipt = original(record, url)
            except Exception as err:
                outcomes.append([record["messageId"], type(err).__name__, getattr(err, "code", None)])
                raise
            outcomes.append([record["messageId"], "receipt", receipt])
            return receipt
        trigger.deliver = observe_delivery
        result = {"response": trigger.handler({"Records": records}, None), "outcomes": outcomes}
    else:
        result = trigger.deliver(records, os.environ["TRIGGER_URL"])
    print(json.dumps(result))
  '';
  control = {
    imports = lib.optionals capacity [
      ../../modules/ec2/ingress.nix
      ../../modules/ec2/gate.nix
      { environment.systemPackages = [ pkgs.iptables ]; }
      ({ name, ... }: {
        imports = [ (import ../../modules/ec2/service-pool.nix { inherit hydra name inventory; }) ];
      })
      ({ nodes, ... }: {
        imports = [
          (import ../../modules/ec2/evaluator-pool.nix {
            inherit inventory;
            addresses = lib.mapAttrs (name: _: nodes.${name}.networking.primaryIPAddress) inventory.hosts;
          })
        ];
      })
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
    ];
  };
in
assert !boundaries || patroni;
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
  in
  {
    name = "hydra-systemd-fleet${lib.optionalString capacity "-capacity"}${lib.optionalString losePeer "-peer-loss"}${lib.optionalString patroni "-patroni"}${lib.optionalString boundaries "-boundaries"}";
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
    testScript = ''
      import json
      import re
      import shlex
      import sys
      import time
      from importlib import import_module
      from functools import partial
      sys.path.insert(0, "${(import ../fleet/fixture.nix { inherit pkgs; }).python}")
      DemoRun = import_module("runner").DemoRun
      SELECTION = import_module("runner").SELECTION
      confirmed_recovery = import_module("runner").confirmed_recovery
      require = import_module("runner").require
      ObservedGrant = import_module("settlement").ObservedGrant
      _LEDGER = import_module("settlement")._LEDGER
      assignments = import_module("settlement").assignments
      exact_evaluations = import_module("settlement").exact_evaluations
      read_evidence = import_module("settlement").read_evidence
      unique_by = import_module("settlement").unique_by
      publication_retried = import_module("settlement").publication_retried
      RecoveryBook = import_module("artifacts").RecoveryBook
      _WINNERS = import_module("artifacts")._WINNERS
      compare_reports = import_module("rescue").compare_reports
      initial_reports = import_module("rescue").initial_reports
      rescue_source = import_module("rescue").rescue_source
      settled_fleet = import_module("rescue").settled_fleet
      verify_evaluator_release = import_module("release").verify_evaluator_release
      exact_late_seal = import_module("late_report").exact_late_seal
      ${builtins.readFile ./retirement.py}
      from datetime import timedelta
      GARAGE_BUCKET = ${builtins.toJSON garageBucket}
      GARAGE_REGION = ${builtins.toJSON garageRegion}
      GARAGE_PORT = ${toString cachePort}
      QUEUE = ${builtins.readFile ../../examples/managed-ec2/queue-policy.json}
      RDS_HOST = "${writer}"
      ADMIN_PW = "admin-pass-k3s-01"
      CTRL_PW = ${builtins.toJSON passwords.control}
      WORK_PW = ${builtins.toJSON passwords.worker}
      EVAL_A_PW = ${builtins.toJSON passwords.eval-a}
      EVAL_B_PW = ${builtins.toJSON passwords.eval-b}
      OBSERVER_GRANTS = ${builtins.toJSON (builtins.readFile ../../modules/ec2/grant-observer.sql)}
      AUDIT_GRANTS = ${builtins.toJSON (builtins.readFile ../../modules/ec2/grant-release-audit.sql)}
      RETIREMENT_GRANTS = ${builtins.toJSON (builtins.readFile ../../modules/ec2/grant-retirement-audit.sql)}
      DELIVERY_GRANTS = ${builtins.toJSON (builtins.readFile ../../modules/ec2/grant-settlement-audit.sql)}
      BOOTSTRAP_SQL = ${builtins.toJSON (builtins.readFile ../../modules/hydra/bootstrap-rds.sql)}
      TLS_CA = "${tlsCerts}/ca.pem"
      storage = import_module("bootstrap").Storage(
          infra=infra, garage_port=GARAGE_PORT, rds_host=RDS_HOST, tls_ca=TLS_CA,
          bootstrap_sql=BOOTSTRAP_SQL, admin_pw=ADMIN_PW, ctrl_pw=CTRL_PW,
          work_pw=WORK_PW, eval_a_pw=EVAL_A_PW, eval_b_pw=EVAL_B_PW)
      boundaries = ${if boundaries then "True" else "False"}
      lose_peer = ${if losePeer then "True" else "False"}
      ssm_ids = json.loads('${
        builtins.toJSON (
          lib.optionalAttrs (losePeer || capacity) (lib.mapAttrs (_: h: h.instance_id) inventory.hosts)
        )
      }')
      staging_url = "${inventory.staging.url}"
      staging_port = ${toString inventory.staging.port}
      receiver_password = "${receiverPassword}"
      receiver_databases = ${builtins.toJSON fleet.roleDatabases.control}
      endpoints = json.loads('${builtins.toJSON settings.endpoints}')
      slots = ${builtins.toJSON fleet.slots}
      iets = "${iets}/bin/iets"
      parallel_iets = "${packages.hydra-iets}/bin/iets"
      evaluation_args = ${builtins.toJSON evaluationArgs}
      legacy_args = ${builtins.toJSON legacyEvaluationArgs}
      db_addresses = ${builtins.toJSON (lib.optionalAttrs patroni cluster.addresses)}
      db_nodes = ${if patroni then "{node.name: node for node in (db1, db2, db3)}" else "{}"}
      patroni = import_module("patroni")
      local_db = patroni.local_db
      live_writer = partial(patroni.live_writer, db_nodes=db_nodes, db_addresses=db_addresses)
      ${builtins.readFile ./promotion.py}
      ${lib.optionalString (!capacity) (builtins.readFile ./restore.py)}
      ${lib.optionalString (!capacity) (builtins.readFile ./unused.py)}
      ${
        lib.concatMapStringsSep "\n\n" builtins.readFile (
          [ ./setup.py ] ++ lib.optional (!capacity) ./replacement.py ++ [ ./recovery.py ]
        )
        + lib.optionalString capacity "\ncontrols = (*controls, spare)"
        + "\n\n\napplications = (*controls, *evaluators.values(), "
        + lib.optionalString capacity "evaluator3, evaluator4, "
        + "*hosts.values())\n\n\n"
        + builtins.readFile ./boot.py
        + builtins.readFile (if capacity then ./capacity.py else ./driver.py)
      }
    ''
    + lib.optionalString losePeer (builtins.readFile ./receiver.py)
    + lib.optionalString (!patroni && !losePeer && !capacity) (builtins.readFile ./roster_stop.py);
  }
)
