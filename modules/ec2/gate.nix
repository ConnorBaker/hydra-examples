# Serialize only elected gate operations with capacity overrides. A dead
# controller cannot leave timers disabled on other machines. A busy timer
# skips this tick instead of superseding another round during an offline probe.
{ pkgs, lib, ... }:
let
  python = pkgs.python3.withPackages (p: [ p.psycopg2 ]);
in
{
  systemd.services.hydra-host-group.serviceConfig.ExecStart =
    lib.mkForce "${python}/bin/python3 -I ${./gate-pass.py}";
  environment.etc."hydra-fleet/gate-interlock".text = "71564373:inspect-v1\n";
}
