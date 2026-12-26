# Deliberately outside the flake outputs: build only an explicitly selected test.
let
  env = builtins.getEnv;
  root = builtins.getFlake (env "EXAMPLES_REF");
  fixture = path: import (root.outPath + "/tests/${path}");
  name = env "PROBE_NAME";
  upstream = builtins.getFlake (env "HYDRA_REF");
  hydra =
    assert upstream.rev == env "HYDRA_REV";
    upstream;
  failure = root.inputs.nixpkgs.lib.removePrefix "loss-" name;
  pkgs = root.inputs.nixpkgs.legacyPackages.x86_64-linux;
  target =
    if name == "surge" then
      fixture "upstream-recovery/scale-in" { inherit hydra; }
    else if root.inputs.nixpkgs.lib.hasPrefix "loss-" name then
      fixture "systemd-fleet" {
        inherit pkgs failure;
        inherit (root.inputs) hydra;
        patroni = failure == "writer";
        capacity = failure == "supervisor";
      }
    else
      fixture "fleet/postgres" (
        builtins.fromJSON (env "PROBE_OPTIONS")
        // {
          inherit hydra;
          pkgs = hydra.inputs.nixpkgs.legacyPackages.x86_64-linux;
        }
      );
in
{
  drv = target.drvPath;
  out = target.outPath;
}
