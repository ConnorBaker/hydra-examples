# A host-side import directory, never part of a deployment or guest image.
{ pkgs }:
let
  helpers = [
    "artifacts"
    "bootstrap"
    "fixture"
    "late_report"
    "patroni"
    "release"
    "rescue"
    "settlement"
  ];
in
{
  python = pkgs.linkFarm "hydra-fleet-helpers" (
    {
      "runner.py" = ../../modules/hydra/runner.py;
    }
    // builtins.listToAttrs (
      map (n: {
        name = "${n}.py";
        value = ./. + "/${n}.py";
      }) helpers
    )
  );
  # Pass paths and booleans as JSON, not quoted Python source. Preserve
  # Nix string context so every referenced store path is in the closure.
  inputs =
    name:
    {
      paths ? { },
      flags ? { },
      data ? { },
    }:
    assert builtins.all builtins.isBool (builtins.attrValues flags);
    pkgs.writeText "${name}-inputs.json" (
      builtins.toJSON {
        inherit flags data;
        paths = builtins.mapAttrs (_: value: "${value}") paths;
      }
    );
}
