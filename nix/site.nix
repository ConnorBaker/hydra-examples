# No state or cloud access: one consumer selects the same public policy for
# the VM operator, controller image, recovery host and both delivery paths.
{
  recipes,
  hydra,
  nixpkgs,
}:
configuration:
let
  inherit (nixpkgs) lib;
  inherit (hydra.lib) groupedPostgres groupedKubernetes;
  target = nixpkgs.legacyPackages.x86_64-linux;
  compiled =
    import ./workload.nix
      {
        inherit groupedPostgres;
        pkgs = target;
      }
      (configuration {
        pkgs = target;
      });
  inherit (compiled)
    workload
    spec
    sources
    job
    ;
  # Clients need immutable *identities*, not copies of the project's inputs.
  # Only the portable image and workload-sources build job dependencies.
  public = builtins.fromJSON (builtins.unsafeDiscardStringContext (builtins.toJSON workload));
  on = systems: f: lib.genAttrs systems (s: f nixpkgs.legacyPackages.${s} s);
  linux = [
    "x86_64-linux"
    "aarch64-linux"
  ];
  # Use the same input path context as the installed VM operator. The link
  # farm is an image identity; VM hosts install each input individually.
  mkVmFleet =
    deployment:
    recipes.lib.mkVmFleet {
      inherit deployment;
      workload = public;
    };
  operator =
    pkgs:
    import ./apps.nix {
      inherit hydra pkgs;
      source = recipes.outPath;
      workload = public;
    };
  controller = hydra.lib.mkFleetImage {
    pkgs = target;
    inherit job;
    inherit (spec) evaluationArgs;
    portable = true;
  };
in
builtins.seq spec {
  identity = {
    schema = 1;
    recipesRevision = recipes.rev or null;
    hydraRevision = hydra.rev;
    workload = public;
  };
  lanes = lib.mapAttrs' (k: v: lib.nameValuePair v.label k) workload.jobs;
  inherit mkVmFleet;
  mkReceiver = import ../examples/ec2-receiver {
    inherit lib;
    mkStaticEc2 = mkVmFleet;
  };
  mkKubernetes =
    args:
    import ../examples/eks-fleet/manifests.nix (
      args
      // {
        inherit lib groupedPostgres groupedKubernetes;
        workload = public;
        portable = true;
      }
    );
  apps = on (linux ++ [ "aarch64-darwin" ]) (
    pkgs: _:
    let
      commands = import ./commands.nix {
        inherit lib pkgs;
        appsPkg = operator pkgs;
      };
    in
    {
      vm = commands.apps.deploy-ec2;
      kubernetes = commands.apps.deploy-eks-fleet;
    }
  );
  packages = on linux (
    pkgs: system:
    let
      services = import ./packages.nix {
        inherit hydra pkgs system;
        workload = public;
      };
    in
    {
      inherit (services)
        cloud-recover
        cloud-delivery
        cloud-cache
        receiver-grants
        grouped-chart
        ;
    }
    // lib.optionalAttrs (system == "x86_64-linux") {
      workload-sources = sources;
      controller-image = controller;
      worker-image = services.eks-fleet-worker-image;
      inherit (services) cloud-cache-image cloud-delivery-image;
    }
  );
  nixosModules.capacity = import ../modules/ec2/capacity-service.nix {
    inherit hydra;
    workload = public;
  };
}
