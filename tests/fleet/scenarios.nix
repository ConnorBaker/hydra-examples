# Evaluate only the public driver calls. Substituting a recorder for the
# three constructors avoids building VMs, image layers or Hydra programs.
{
  lib,
  hydra,
  fixedHydra,
}:
let
  system = "x86_64-linux";
  # The previous transition fixtures additionally cover a v1-to-v1 upgrade.
  oldest = "7b3457aecdf2b2835441666c17e0490e704e8219";
  grouped = {
    inherit (hydra) rev;
    packages.${system}.hydra-evaluation-reconciler-postgres = "grouped-visit";
  };
  installed = {
    inherit (fixedHydra) rev;
    packages.${system} = "fixed-upgrade";
  };
  record =
    driver: args:
    assert
      args.hydra.rev == (
        if !(args.oldStream or false) then
          grouped.rev
        else if (args.upgradeTo or null) == null then
          installed.rev
        else
          oldest
      );
    assert (args.upgradeTo or null) == null || args.upgradeTo == "fixed-upgrade";
    assert (args.nextVisit or null) == null || args.nextVisit == "grouped-visit";
    {
      inherit driver;
      options =
        removeAttrs args [
          "hydra"
          "pkgs"
          "nixpkgs"
          "deployEksFleet"
          "eksFleetImage"
          "eksFleetWorkerImage"
          "smoke"
          "history"
          "upgradeTo"
          "nextVisit"
        ]
        // lib.optionalAttrs (args ? smoke) { inherit (args) smoke; }
        // lib.optionalAttrs (args ? history) { history = args.history.next.options or { }; }
        // lib.optionalAttrs (args ? upgradeTo) {
          upgrade = args.upgradeTo != null;
          visit = args.nextVisit != null;
        };
    };
  fixtures = import ../../nix/fixtures.nix {
    inherit system;
    hydra = grouped;
    fixedHydra = installed;
    pkgs = { };
    postgres = record "postgres";
    k3s = record "k3s";
    systemd = record "systemd";
  };
  common = {
    inherit
      system
      fixtures
      config
      ;
    pkgs = { };
    nixpkgs = { };
    hydra = grouped;
    appsPkg.smoke = true;
  };
  config = {
    packages = import ../../nix/packages.nix common;
    checks = import ../../nix/checks.nix (
      common
      // {
        inherit lib;
        commands = { };
        source = null;
        mkEc2Fleet = null;
        nixosHaFixture = null;
        eksFleet = null;
      }
    );
  };
  cases = lib.importJSON ./scenarios.json;
  compare =
    name: expected:
    let
      selected = config.${expected.target}.${name};
    in
    if
      selected != removeAttrs expected [
        "target"
        "alias"
      ]
    then
      throw "wrong fixture selected for ${name}"
    else if (expected.alias or false) && config.checks.${name} != selected then
      throw "changed check alias for ${name}"
    else
      name;
  wrongStream = {
    hydra = grouped;
    oldStream = true;
  };
  refused = args: !(builtins.tryEval (record "postgres" args)).success;
in
assert refused wrongStream;
assert refused { hydra = installed; };
assert refused {
  hydra = installed;
  oldStream = true;
  nextVisit = "fixed-visit";
};
assert refused {
  hydra.rev = oldest;
  oldStream = true;
  upgradeTo = "grouped-upgrade";
};
lib.mapAttrsToList compare cases
