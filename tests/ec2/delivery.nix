# Use NixOS's real unit assembly, restricted to the two delivery units. No
# system closure, broker connection or timer activation in the test.
{ pkgs, delivery }:
let
  inherit (pkgs) lib;
  assemble =
    enabled:
    let
      inherit
        (import (pkgs.path + "/nixos/lib/eval-config.nix") {
          inherit pkgs;
          system = pkgs.stdenv.hostPlatform.system;
          modules = [
            {
              systemd = {
                packages = [ delivery ];
                services.cloud-delivery.environment.SSL_CERT_FILE = "/etc/roots.pem";
                timers = lib.optionalAttrs enabled { cloud-delivery.wantedBy = [ "timers.target" ]; };
              };
              system.stateVersion = "26.05";
            }
          ];
        })
        config
        ;
      utils = import (pkgs.path + "/nixos/lib/utils.nix") { inherit pkgs lib config; };
    in
    utils.systemdUtils.lib.generateUnits {
      type = "system";
      packages = lib.filter (p: p == delivery) config.systemd.packages;
      units = lib.filterAttrs (n: _: lib.hasPrefix "cloud-delivery." n) config.systemd.units;
      upstreamUnits = [ ];
      upstreamWants = [ "multi-user.target.wants" ];
    };
in
pkgs.runCommand "hydra-delivery-units"
  {
    off = assemble false;
    on = assemble true;
  }
  ''
    for dir in "$off" "$on"; do
      cd "$dir"
      grep -F 'SSL_CERT_FILE=/etc/roots.pem' cloud-delivery.service.d/overrides.conf
      grep -Fx 'LoadCredential = delivery:/etc/hydra-delivery.json' cloud-delivery.service
      grep -Fx "ExecStart = $(readlink -f ${delivery}/bin/cloud-delivery) %d/delivery" cloud-delivery.service
      grep -Fx 'OnBootSec = 30s' cloud-delivery.timer
      grep -Fx 'OnUnitInactiveSec = 15s' cloud-delivery.timer
    done
    test ! -L "$off/timers.target.wants/cloud-delivery.timer"
    test "$on/timers.target.wants/cloud-delivery.timer" -ef "$on/cloud-delivery.timer"
    env -u SSL_CERT_FILE ${delivery}/bin/cloud-delivery --help
    touch "$out"
  ''
