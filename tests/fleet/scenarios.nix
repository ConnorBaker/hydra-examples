# Evaluate driver selection without booting a guest. Replacing the
# three constructors also avoids building image layers or Hydra programs.
{
  lib,
  hydra,
}:
let
  system = "x86_64-linux";
  record =
    driver: args:
    assert args.hydra.rev == hydra.rev && args.pkgs == pkgs;
    assert
      driver != "k3s"
      || (
        args.nixpkgs == "nixpkgs"
        && args.deployEksFleet == "installer"
        && args.eksFleetWorkerImage == "worker"
      );
    assert
      !(args ? oldStream || args ? upgradeTo || args ? nextVisit || args ? history || args ? profile);
    {
      inherit driver;
      options = removeAttrs args [
        "hydra"
        "pkgs"
        "nixpkgs"
        "deployEksFleet"
        "eksFleetImage"
        "eksFleetWorkerImage"
      ];
    };
  pkgs = {
    fixture = true;
  };
  appsPkg = {
    smoke = true;
    deployEksFleet = "installer";
  };
  fixtures = import ../../nix/fixtures.nix {
    inherit hydra pkgs appsPkg;
    nixpkgs = "nixpkgs";
    images = {
      eks-fleet-image = "normal";
      eks-fleet-worker-image = "worker";
    };
    loadImage = "load";
    postgres = record "postgres";
    k3s = args: record "k3s" args // { image = args.eksFleetImage; };
    systemd = record "systemd";
  };
  config = {
    packages = import ../../nix/packages.nix { inherit pkgs hydra system; };
    checks = import ../../nix/checks.nix {
      inherit
        lib
        pkgs
        hydra
        system
        appsPkg
        config
        fixtures
        ;
      commands = { };
      source = null;
      eksFleet = null;
    };
  };
  targets = {
    inherit (config) checks;
    inherit (fixtures) optIn;
  };
  cases = lib.importJSON ./scenarios.json;
  expectedNames = target: builtins.attrNames (lib.filterAttrs (_: c: c.target == target) cases);
  compare =
    name:
    {
      target,
      driver,
      options,
    }:
    let
      selected = targets.${target}.${name};
      # Check by name, independently of the options used to select the image.
      loadImage = builtins.elem name [
        "eks-fleet-k3s-load"
        "eks-fleet-k3s-controls"
      ];
      wanted = {
        inherit driver options;
      }
      // lib.optionalAttrs (driver == "k3s") {
        image = if loadImage then "load" else "normal";
      };
    in
    if selected == wanted then name else throw "wrong fixture selected for ${name}";
  refused = args: !(builtins.tryEval (record "postgres" args)).success;
in
assert refused {
  inherit hydra pkgs;
  oldStream = true;
};
assert refused {
  inherit pkgs;
  hydra.rev = "other-revision";
};
assert
  fixtures.privateGuests == {
    ha-roster = {
      driver = "systemd";
      options = {
        fullRoster = true;
        patroni = true;
        sharedEvaluation = true;
      };
    };
    eks-roster = {
      driver = "k3s";
      image = "normal";
      options = {
        pooled = true;
        sharedEvaluation = true;
      };
    };
  };
assert
  builtins.attrNames config.packages == [
    "eks-fleet-image"
    "eks-fleet-worker-image"
  ];
assert builtins.length (builtins.attrNames fixtures.checks) == 24;
assert builtins.attrNames fixtures.checks == expectedNames "checks";
assert builtins.length (builtins.attrNames fixtures.optIn) == 26;
assert fixtures.optIn ? postgres-linkage;
assert
  builtins.attrNames (removeAttrs fixtures.optIn [ "postgres-linkage" ]) == expectedNames "optIn";
assert builtins.intersectAttrs config.checks (fixtures.optIn // fixtures.privateGuests) == { };
lib.mapAttrsToList compare cases
