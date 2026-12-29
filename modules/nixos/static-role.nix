# The same host-side installer, boot ordering and application services on EC2
# and in the VM drill. Only the drill injects local S3 credentials.
{
  hydra,
  inventory,
  fleet,
  writer,
  cache,
  stagingBackends ? inventory.staging.hosts,
  localWriterProxy ? false,
  fixtureCredentials ? false,
}:
name:
{
  config,
  pkgs,
  lib,
  ...
}:
let
  groupedPostgres = ../hydra/grouped;
  host = inventory.hosts.${name};
  inherit (host) role;
  inherit (inventory) endpoints staging;
  lanes = fleet.profiles;
  packages = hydra.packages.${pkgs.stdenv.hostPlatform.system};
  roles = import ./fleet.nix {
    inherit
      lib
      pkgs
      packages
      endpoints
      lanes
      ;
    staging = inventory.staging // {
      hosts = stagingBackends;
    };
  };
  worker = role == "worker";
  control = role == "control";
  evaluator = role == "evaluator";
  pgRole = if evaluator then "eval-${host.lane}" else role;
  dir = "/run/hydra-fleet";
  state = "/var/lib/hydra-fleet-install";
  port =
    {
      control = 8080;
      evaluator = endpoints.evaluators.${host.lane}.port;
      worker = endpoints.workers.${host.slot}.port;
    }
    .${role};
  source = import ../hydra/demo-job.nix { inherit pkgs; };
  # Both the live provisioning commands and the offline boot check use the
  # pinned paths from this very system, not the installer's ambient PATH.
  iets = hydra.inputs.iets.packages.${pkgs.stdenv.hostPlatform.system}.default;
  settings = {
    inherit writer cache;
    inherit (config.hydraExamples) controllerIntervalMs;
    inherit (inventory) settings hosts staging;
    inputs = lib.genAttrs lanes (lane: builtins.hashString "sha256" (toString (source lane)));
    iets = "${iets}/bin/iets";
    psql = "${pkgs.postgresql}/bin/psql";
  };
  model = pkgs.writeText "hydra-static.json" (builtins.toJSON settings);
  plan = pkgs.writeShellApplication {
    name = "hydra-fleet-plan";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      case "$1" in setup|preparing|installation|files|expected|validKeys) ;; *) exit 2 ;; esac
      export HYDRA_PHASE="$1"
      umask 077
      input=$(mktemp)
      trap 'rm -f "$input"' EXIT
      cat > "$input"
      export HYDRA_ARGUMENT="$input"
      # shellcheck disable=SC2016
      ${pkgs.nix}/bin/nix-instantiate --eval --strict --json --expr '
        let
          # The model roots the binaries. Only the JSON decoder needs a context-free string.
          settings = builtins.fromJSON (builtins.unsafeDiscardStringContext (builtins.readFile ${model}));
          deps = { lib = import ${pkgs.path}/lib; groupedPostgres = ${groupedPostgres}; };
          plan = import ${./static-plan.nix} (settings // deps);
          arg = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_ARGUMENT"));
          phase = builtins.getEnv "HYDRA_PHASE";
        in if phase == "files" then plan.files "${name}" arg else builtins.getAttr phase plan arg'
    '';
  };
  # A matching route alone cannot authorize a v1 host to create state.
  # Bind the routing choice to every host before provisioning, including
  # workers. Keep the original identity byte-for-byte on existing fleets.
  identity = {
    registration = "registration-v2";
    inherit
      name
      host
      writer
      cache
      ;
  }
  // lib.optionalAttrs (inventory.settings.sharedEvaluation or false) { shared_evaluation = true; };
  spec = {
    inherit name role;
    inherit (settings) psql;
    inspect = "${hydra.lib.fleetObserver}/fleet-inspect.sql";
    descriptor = identity // {
      inherit endpoints staging;
    };
    databases = fleet.roleDatabases.${pgRole};
    identity = builtins.toJSON identity;
    credentials = [
      "password"
      "ca.pem"
    ]
    ++ lib.optional control "input-key"
    ++ lib.optionals worker (
      [
        "signing"
        "trusted"
      ]
      ++ lib.optional fixtureCredentials "aws"
    );
    config = [
      "record.json"
      "live.json"
    ];
    pg = (fleet.postgres "${dir}/ca.pem").roleServiceConf {
      inherit writer localWriterProxy;
      role = pgRole;
      detectSilentPeer = control;
      password = "@PASSWORD@";
    };
  }
  // lib.optionalAttrs control {
    inherit (import groupedPostgres) rosterPlan;
  }
  // lib.optionalAttrs worker { replicas = lib.length staging.hosts; };
  planLib = import ./static-plan.nix (settings // { inherit lib groupedPostgres; });
  installer = pkgs.writeShellApplication {
    name = "hydra-fleet-install";
    runtimeInputs = [
      plan
      pkgs.systemd
      pkgs.nix
    ]
    ++ lib.optional evaluator packages.hydra-evaluator-worker
    ++ lib.optionals control [
      packages.hydra-managed-warm-setup-postgres
      packages.hydra-evaluation-reconciler-postgres
    ];
    text = ''
      export NIX_CONFIG='experimental-features = nix-command'
      exec ${pkgs.python3}/bin/python3 -I ${./install_role.py} ${pkgs.writeText "hydra-${name}.json" (builtins.toJSON spec)} "$@"
    '';
  };
  ready = pkgs.writeShellApplication {
    name = "hydra-fleet-ready";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.systemd
      pkgs.curl
      pkgs.jq
    ];
    text = ''
      for _ in {1..45}; do
        if ${lib.concatMapStringsSep " && " (unit: "systemctl is-active --quiet ${unit}") services} &&
          ${
            if control then
              "curl -fsS --max-time 2 http://localhost:8080/api/v1/ready | jq -e '.ready == true' >/dev/null"
            else
              "timeout 2 bash -c 'exec 3<>/dev/tcp/127.0.0.1/${toString port}' "
          }; then
          exit 0
        fi
        sleep 1
      done
      exit 1
    '';
  };
  prepare = pkgs.writeShellScript "hydra-fleet-prepare" ''
    set -eu
    ${lib.getExe installer} restore credentials
    ${lib.optionalString (!worker) ''
      export PATH=${
        lib.makeBinPath [
          pkgs.coreutils
          pkgs.nix
        ]
      }:$PATH
      export NIX_CONFIG='experimental-features = nix-command'
      # LoadCredential can expose an ACL mask in the group mode bits. Hydra
      # requires zero group/other bits for a file containing a password.
      install -m 0700 -d ${dir}/private
      install -o hydra-fleet -g hydra-fleet -m 0400 ${dir}/pg.conf ${dir}/private/pg.conf
      install -m 0755 -d ${dir}/sources
      ${lib.concatMapStringsSep "\n" (job: ''
        install -m 0644 ${source job} ${dir}/sources/${job}.nix
        nix-instantiate ${dir}/sources/${job}.nix -A ci.job --add-root ${dir}/sources/${job}.drv
      '') lanes}
      ${lib.optionalString control ''
        install -m 0755 -d /var/lib/staging
        nix copy --derivation --to 'file:///var/lib/staging?secret-key=${state}/credentials/input-key&compression=none' ${dir}/sources/*.drv
      ''}
    ''}
  '';
  services =
    if control then
      [
        "hydra-planner"
        "hydra-gateway"
        "hydra-scheduler"
      ]
      ++ map (lane: "hydra-reconcile-${lane}") lanes
    else
      [ (if worker then "hydra-worker" else "hydra-evaluator") ];
  configUnit = "hydra-fleet-config.service";
  credentialsUnit = "hydra-fleet-credentials.service";
  once = exec: {
    Type = "oneshot";
    RemainAfterExit = true;
    ExecStart = exec;
  };
  depends = units: {
    requires = units;
    after = units;
  };
in
{
  imports = [
    {
      # Deployment cadence does not identify a journal or placement.
      options.hydraExamples.controllerIntervalMs = lib.mkOption {
        type = lib.types.ints.between 250 60000;
        default = 1000;
        description = "Delay between controller scheduling passes, in milliseconds.";
      };
    }
    {
      inherit (roles) control worker;
      evaluator = roles.evaluation host.lane;
    }
    .${role}
  ];
  networking.firewall.allowedTCPPorts = [ port ];
  environment.etc = lib.optionalAttrs evaluator {
    "hydra-fleet/journal.json".text = builtins.toJSON (planLib.journal host.lane);
  };
  environment.systemPackages = [
    installer
    plan
    pkgs.postgresql
  ]
  ++ lib.optional (!worker) ready
  ++ lib.optional evaluator packages.hydra-evaluator-worker
  ++ lib.optionals control (
    with packages;
    [
      hydra-managed-warm-setup-postgres
      hydra-evaluation-reconciler-postgres
      hydra-scheduler-postgres
    ]
  );
  systemd = {
    tmpfiles.rules = [ "d ${dir} 0755 root root -" ];
    # Stopping a controller target must also stop polling, not merely
    # remove the monitor's standby hint. A running one-shot finishes its
    # current pass. Neither workers nor evaluator producers are drained here.
    timers = lib.optionalAttrs control { hydra-host-group.partOf = [ "hydra-fleet.target" ]; };
    services = lib.mkMerge [
      (lib.mkIf control (
        lib.genAttrs services (_: {
          partOf = [ "hydra-fleet.target" ];
        })
      ))
      (
        lib.genAttrs (services ++ lib.optional control "hydra-host-group") (_: depends [ configUnit ])
        // {
          hydra-fleet-credentials = depends [ "nix-daemon.socket" ] // {
            serviceConfig = once prepare;
          };
          hydra-fleet-config = depends [ credentialsUnit ] // {
            serviceConfig = once "${lib.getExe installer} restore config";
          };
        }
        // lib.optionalAttrs (!worker) {
          hydra-fleet-autostart = {
            wantedBy = [ "multi-user.target" ];
            unitConfig.ConditionPathExists = "${state}/armed/host";
            serviceConfig = once "${lib.getExe installer} autostart";
          };
        }
      )
      # network-online.target alone doesn't order shutdown against NixOS
      # static address removal. Retain the private route through the last
      # database poll. After= does not start an unused network provider.
      (lib.genAttrs (services ++ lib.optional control "hydra-host-group") (_: {
        after = map (iface: "network-addresses-${iface}.service") (
          builtins.attrNames config.networking.interfaces
        );
      }))
      # On the grouped Patroni layout libpq reaches the writer through
      # local HAProxy. Keep it up through each client's last poll on stop.
      # A proxy restart must not itself restart (or stop) a Hydra service.
      # Workers already have this ordering for their signed staging route.
      (lib.mkIf (!worker && config.services.haproxy.enable) (
        lib.genAttrs (lib.remove "hydra-planner" services ++ lib.optional control "hydra-host-group") (_: {
          after = [ "haproxy.service" ];
          wants = [ "haproxy.service" ];
        })
      ))
      (lib.mkIf control { hydra-scheduler = depends [ "hydra-planner.service" ]; })
      (lib.mkIf worker {
        hydra-worker = {
          serviceConfig.EnvironmentFile = "${dir}/trust";
          preStart = ''
            if ! test -e /var/lib/execution; then
              ${lib.getExe packages.hydra-managed-warm-executor} --init-managed-nix /var/lib/execution
            fi
          '';
        };
      })
    ];
    targets.hydra-fleet = lib.mkIf (!worker) {
      description = "Provisioned Hydra ${role}";
      requires = [ configUnit ];
      after = [ configUnit ];
      wants = map (s: "${s}.service") services ++ lib.optional control "hydra-host-group.timer";
    };
  };
}
