{ deployment }:
{
  lib,
  pkgs,
  utils,
  ...
}:
let
  args = import ../hydra/cache-gateway.nix {
    inherit lib;
    inherit (deployment) cache;
    reader = false;
    pod = false;
  };
in
{
  systemd.services = {
    hydra-worker = {
      requires = [ "hydra-cloud-cache.service" ];
      after = [ "hydra-cloud-cache.service" ];
    };
    hydra-cloud-cache = {
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      unitConfig.StopWhenUnneeded = true;
      serviceConfig = {
        Type = "exec";
        Restart = "on-failure";
        RestartSec = 3;
        DynamicUser = true;
        NoNewPrivileges = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        UMask = "0077";
        # No RCLONE_* overrides or local application-default credentials.
        ExecStart = utils.escapeSystemdExecArgs (
          [
            "${pkgs.coreutils}/bin/env"
            "-i"
            "HOME=${pkgs.emptyDirectory}"
            "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
            (lib.getExe pkgs.rclone)
          ]
          ++ args
        );
      };
      # After= waits for this GET, not just the local socket bind.
      postStart = ''
        set -o pipefail
        ${lib.getExe pkgs.curl} -qfsS --noproxy 127.0.0.1 --max-time 5 \
          --retry-all-errors --retry 20 --retry-delay 1 --retry-max-time 45 \
          http://127.0.0.1:18082/cache/nix-cache-info |
          ${pkgs.gnugrep}/bin/grep -Fx 'StoreDir: /nix/store' >/dev/null
      '';
    };
  };
}
