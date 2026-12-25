f:
let
  module =
    (f.inputs.nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [ f.nixosModules.ec2-capacity ];
    }).options.services.hydra-capacity;
  names = builtins.mapAttrs (_: builtins.attrNames);
  describe = v: if builtins.isFunction v then builtins.functionArgs v else builtins.typeOf v;
  outputs = builtins.mapAttrs (
    _: v: {
      drv = v.drvPath;
      out = v.outPath;
    }
  );
  paths = builtins.mapAttrs (_: c: c.config.system.build.toplevel.drvPath);

  managed = f.lib.mkEc2Fleet {
    profile = "managed-ec2";
    region = "us-east-2";
    cache_bucket = "hydra-fixture-cache";
    writer = "rds.example.internal";
    execution = "10.42.0.20";
    ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture";
    nodes = {
      front1 = {
        role = "frontend";
        ip = "10.42.0.21";
      };
      front2 = {
        role = "frontend";
        ip = "10.42.1.21";
      };
      execution = {
        role = "execution";
        ip = "10.42.0.20";
      };
    };
  };

in
{
  checks = outputs f.checks.x86_64-linux;
  packages = outputs f.packages.x86_64-linux;
  fixed = paths f.nixosConfigurations;
  managed = paths managed;

  interface = {
    top = builtins.attrNames f.outputs;
    targets = builtins.mapAttrs (_: names) { inherit (f) packages checks devShells; };
    apps = builtins.mapAttrs (
      _:
      builtins.mapAttrs (
        _: a: {
          inherit (a) type;
          name = baseNameOf a.program;
        }
      )
    ) f.apps;
    library = builtins.mapAttrs (_: describe) f.lib;
    renderer = builtins.mapAttrs (_: describe) f.lib.eksFleet;
    modules = builtins.attrNames f.nixosModules;
    formatter = builtins.attrNames f.formatter;
    options = builtins.mapAttrs (name: o: {
      type = o.type.name;
      default = if name == "package" then o.default.name else o.default;
    }) module;
  };
  programs = builtins.mapAttrs (_: a: a.program) f.apps.x86_64-linux;
}
