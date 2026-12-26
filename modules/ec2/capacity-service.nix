# Deploy on two independent trusted operator machines, NOT on application
# roles. No secret, installation record or deployment value in the Nix store.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.hydra-capacity;
  name = "hydra-capacity";
  state = "/var/lib/${name}";
  # This program never evaluates an installation or calls fleet install.
  agent = pkgs.writeShellScript "hydra-capacity-watch" ''
    set -eu
    exec ${lib.getExe cfg.package} ${state} watch < ${state}/inventory.json
  '';
in
{
  options.services.hydra-capacity = {
    enable = lib.mkEnableOption "an elected managed-ec2 capacity replica";
    package = lib.mkOption {
      type = lib.types.package;
      default = import ./static-operator.nix {
        inherit pkgs;
        fleetSource = "/no-install-on-capacity-replica";
      };
      description = "Grouped fleet operator; provision its protected runtime directory with fleet replica.";
    };
  };
  config = lib.mkIf cfg.enable {
    users.groups.${name} = { };
    users.users.${name} = {
      isSystemUser = true;
      group = name;
      home = state;
    };
    systemd.services.${name} = {
      description = "Elected managed Hydra worker capacity";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      unitConfig = {
        ConditionPathExists = "${state}/capacity.json";
        StartLimitIntervalSec = 300;
        StartLimitBurst = 5;
      };
      environment = {
        HOME = state;
        # OpenSSH launches the pinned proxy and readiness command via SHELL.
        SHELL = pkgs.runtimeShell;
      };
      serviceConfig = {
        Type = "exec";
        User = name;
        Group = name;
        WorkingDirectory = state;
        ExecStart = agent;
        # The watchdog starts a new pass, never retries a provider command.
        # A persistent exception trips the start limit and needs attention.
        Restart = "on-failure";
        RestartSec = 30;
        KillMode = "control-group";
        UMask = "0077";
        ProtectSystem = "strict";
        ReadWritePaths = [ state ];
        PrivateTmp = true;
        ProtectHome = true;
        NoNewPrivileges = true;
        ProtectKernelModules = true;
        ProtectKernelTunables = true;
      };
    };
  };
}
