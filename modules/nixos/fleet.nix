# Runtime roles for the shared grouped fleet. Installation must write the
# checked JSON plus a role-specific pg_service.conf before starting a role.
# Keep runtime credentials out of evaluation. No implicit worker admission:
# a new systemd invocation needs a new positive route challenge and gate.
{
  lib,
  pkgs,
  packages,
  endpoints,
  lanes,
  staging,
  configDir ? "/run/hydra-fleet",
}:
let
  unit = command: {
    # A spare's supervisor needs the child command, not its own merged ExecStart.
    _module.args.hydraCommand = command;
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    environment.LEAN_NUM_THREADS = "2";
    serviceConfig = {
      Type = "exec";
      User = "hydra-fleet";
      Group = "hydra-fleet";
      NoNewPrivileges = true;
      Restart = "on-failure";
      RestartSec = 3;
      ExecStart = command;
    };
  };
  service =
    command:
    lib.recursiveUpdate (unit command) {
      serviceConfig = {
        # Root commands retain their own pg.conf. The unit sees a read-only
        # bind of a 0400 file whose source directory only root can traverse.
        BindReadOnlyPaths = [ "${configDir}/private/pg.conf:${configDir}/pg.conf" ];
      };
    };
  # A role's PostgreSQL client reads serviceFile from JSON. Validate every
  # lane against the read-only mount, without copying runtime data to Nix.
  controller =
    file: command:
    lib.recursiveUpdate (service command) {
      environment = {
        HOME = "/tmp";
        TMPDIR = "/tmp";
      };
      preStart = ''
        ${lib.getExe pkgs.jq} -se --arg expected ${lib.escapeShellArg "${configDir}/pg.conf"} '
          length == 1 and ([.. | objects | select(has("serviceFile")) | .serviceFile]
            | length > 0 and all(. == $expected))
        ' ${lib.escapeShellArg "${configDir}/${file}"} >/dev/null 2>&1 || {
          echo 'Expected all serviceFile paths to match the PostgreSQL mount' >&2
          exit 1
        }
      '';
      serviceConfig = {
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        UMask = "0077";
      };
    };
  # A poller stops after its in-flight pass. Initial cgroup-wide
  # SIGTERM also kills psql mid-query. Retain the normal systemd
  # deadline and final SIGKILL for the entire group.
  poller =
    file: command:
    lib.recursiveUpdate (controller file "${command} ${configDir}/${file}") {
      serviceConfig.KillMode = "mixed";
    };
  account = {
    users.groups.hydra-fleet = { };
    users.users.hydra-fleet = {
      isSystemUser = true;
      group = "hydra-fleet";
      home = "/var/lib/hydra-fleet";
      createHome = true;
    };
  };
  scheduler = lib.getExe packages.hydra-scheduler-postgres;
  reconciler = lib.getExe packages.hydra-evaluation-reconciler-postgres;
  evaluator = lib.getExe packages.hydra-evaluator-worker;
  gateway = "${packages.hydra-lean-runtime.components.hydra-web-gateway}/bin/hydra-web-gateway";
  planner = lib.getExe packages.hydra-scheduler-highs;
in
{
  control = {
    imports = [ account ];
    # The operator populates a signed, public-by-path binary cache on each
    # control machine. Never serve signing keys from the cache directory.
    networking.firewall.allowedTCPPorts = [ staging.port ];
    services.nginx = {
      enable = true;
      virtualHosts.staging = {
        listen = [
          {
            addr = "0.0.0.0";
            inherit (staging) port;
          }
        ];
        root = "/var/lib/staging";
        extraConfig = "access_log /var/log/nginx/staging.log combined;";
      };
    };
    systemd.timers.hydra-host-group.timerConfig = {
      OnActiveSec = "1s";
      OnUnitInactiveSec = "10s";
      AccuracySec = "1s";
    };
    systemd.services = {
      hydra-planner = unit "${planner} 127.0.0.1:${toString endpoints.planner.port}";
      hydra-gateway = service "${gateway} ${configDir}/gateway.json 8080";
      hydra-scheduler = poller "shared-schedule.json" "${scheduler} schedule-managed-warm-shared-group";
      hydra-host-group =
        lib.recursiveUpdate
          (controller "host-group.json" "${scheduler} reconcile-managed-host-group ${configDir}/host-group.json --once")
          {
            serviceConfig = {
              Type = "oneshot";
              Restart = "no";
              TimeoutStartSec = "90s";
            };
          };
    }
    // lib.listToAttrs (
      map (
        lane:
        lib.nameValuePair "hydra-reconcile-${lane}" (
          poller "reconcile-${lane}.json" "${reconciler} --poll-roster"
        )
      ) lanes
    );
  };
  evaluation = lane: {
    imports = [ account ];
    systemd.services.hydra-evaluator =
      lib.recursiveUpdate
        (service "${evaluator} --serve-postgres ${configDir}/evaluator.json 0.0.0.0:${
          toString endpoints.evaluators.${lane}.port
        }")
        {
          environment.IETS_NIX_FALLBACK = "never";
        };
  };
  worker = {
    # Same signed input set on all replicas. This proxy is not a trust
    # root: only the worker's pinned input keys authorize imports.
    services.haproxy = {
      enable = true;
      config = ''
        defaults
          mode http
          timeout connect 2s
          timeout client 60s
          timeout server 60s
        listen hydra-staging
          bind ${lib.removePrefix "http://" staging.url}
          option log-health-checks
          option httpchk GET /nix-cache-info
          http-check expect status 200
          default-server check inter 1s fall 2 rise 1
          ${lib.concatMapStringsSep "\n  " (
            name: "server ${name} ipv4@${name}:${toString staging.port}"
          ) staging.hosts}
      '';
    };
    # This manager must be able to create systemd units. Its Nix builders
    # run separately, in sandboxes, not as the manager's identity.
    systemd.services.hydra-worker = {
      after = [
        "network-online.target"
        "nix-daemon.socket"
        "haproxy.service"
      ];
      wants = [
        "network-online.target"
        "haproxy.service"
      ];
      serviceConfig = {
        Type = "exec";
        Restart = "no";
        UMask = "0077";
      };
      script = ''
        export HYDRA_WORKER_INSTANCE="$INVOCATION_ID"
        exec ${lib.getExe packages.hydra-managed-warm-worker-postgres} ${configDir}/worker.json
      '';
    };
  };
}
