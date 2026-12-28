# Exactly the same renderer in the installer, PostgreSQL checks and K3s VM.
# Do not resolve a path flake from the operator's working directory: that can
# copy ignored deployment state, including credentials, into the Nix store.
{ lib }:
let
  source = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../examples/eks-fleet/pools.nix
      ../examples/eks-fleet/config.nix
      ../examples/eks-fleet/manifests.nix
      ../examples/eks-fleet/private-postgres.nix
      ../modules/eks/builders.nix
      ../modules/eks/cloud-cache.nix
      ../modules/hydra/cache-gateway.nix
      ../modules/eks/constructors.nix
      ../modules/eks/control-plane.nix
      ../modules/eks/daemon.nix
      ../modules/eks/evaluators.nix
      ../modules/eks/foundation.nix
      ../modules/eks/networking.nix
      ../modules/hydra/demo.nix
      ../modules/hydra/grouped/default.nix
      ../modules/hydra/grouped/evaluation.nix
      ../modules/hydra/grouped/fleet.nix
      ../modules/hydra/grouped/installation.nix
      ../modules/hydra/grouped/postgres.nix
      ../modules/hydra/grouped/roster-plan.json
      ../modules/hydra/grouped/topology.nix
    ];
  };
in
{
  inherit source;
  renderer = "${source}/examples/eks-fleet/manifests.nix";
}
