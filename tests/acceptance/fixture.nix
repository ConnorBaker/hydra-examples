# Private opt-ins use exactly the same Hydra and nixpkgs inputs as the public checks.
let
  env = builtins.getEnv;
  root = builtins.getFlake (env "EXAMPLES_REF");
  inherit (root.inputs) hydra nixpkgs;
  pkgs = nixpkgs.legacyPackages.x86_64-linux;
  fixture = path: import (root.outPath + "/tests/${path}");
  inherit (import (root.outPath + "/tests/acceptance/fixtures.nix") root) privateGuests;
  name = env "PROBE_NAME";
  failure = nixpkgs.lib.removePrefix "loss-" name;
  target =
    if builtins.hasAttr name privateGuests then
      privateGuests.${name}
    else if name == "surge" then
      fixture "probes/scale-in" { inherit hydra; }
    else if nixpkgs.lib.hasPrefix "loss-" name then
      fixture "systemd-fleet" {
        inherit pkgs hydra failure;
        patroni = failure == "writer";
        capacity = failure == "supervisor";
      }
    else
      fixture "fleet/postgres" (builtins.fromJSON (env "PROBE_OPTIONS") // { inherit pkgs hydra; });
in
assert { inherit (hydra) rev narHash; } == builtins.fromJSON (env "HYDRA_PIN");
{
  drv = target.drvPath;
  out = target.outPath;
}
