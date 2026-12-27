# Evaluate the public interface on every advertised system. Full grouped EC2
# systems require mocked deployment outputs; see tests/ec2/plan.nix instead.
f:
let
  module =
    (f.inputs.nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [ f.nixosModules.ec2-capacity ];
    }).options.services.hydra-capacity;
  names = builtins.mapAttrs (_: builtins.attrNames);
  describe = v: if builtins.isFunction v then builtins.functionArgs v else builtins.typeOf v;
  target = _: v: {
    drv = v.drvPath;
    out = v.outPath;
  };
  systems = fn: builtins.mapAttrs (_: builtins.mapAttrs fn);
  app = _: a: {
    inherit (a) type program;
    # Preserve the exported program's actual derivation, not a rebuilt copy.
    inputs = builtins.attrNames (builtins.getContext a.program);
  };
in
{
  hydra = { inherit (f.inputs.hydra) rev narHash; };
  checks = systems target f.checks;
  packages = systems target f.packages;
  optIn = builtins.mapAttrs target (import (f.outPath + "/tests/acceptance/fixtures.nix") f).optIn;
  devShells = systems target f.devShells;
  formatter = builtins.mapAttrs target f.formatter;
  apps = systems app f.apps;
  interface = {
    top = builtins.attrNames f.outputs;
    configurations = builtins.attrNames (f.nixosConfigurations or { });
    targets = builtins.mapAttrs (_: names) {
      inherit (f)
        packages
        checks
        devShells
        apps
        ;
    };
    library = builtins.mapAttrs (_: describe) f.lib;
    renderer = builtins.mapAttrs (_: describe) f.lib.eksFleet;
    modules = builtins.attrNames f.nixosModules;
    options = builtins.mapAttrs (name: o: {
      type = o.type.name;
      default = if name == "package" then o.default.name else o.default;
    }) module;
  };
}
