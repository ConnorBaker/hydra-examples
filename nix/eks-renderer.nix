# Exactly the same renderer in the installer, PostgreSQL checks and K3s VM.
# Do not resolve a path flake from the operator's working directory: that can
# copy ignored deployment state, including credentials, into the Nix store.
{ lib }:
let
  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../examples/eks-fleet/pools.nix
      ../examples/eks-fleet/config.nix
      ../examples/eks-fleet/manifests.nix
      ../examples/eks-fleet/private-postgres.nix
      ../modules/eks/builders.nix
      ../modules/eks/constructors.nix
      ../modules/eks/control-plane.nix
      ../modules/eks/daemon.nix
      ../modules/eks/evaluators.nix
      ../modules/eks/foundation.nix
      ../modules/eks/networking.nix
      (lib.fileset.fileFilter (file: file.hasExt "nix") ../modules/hydra)
    ];
  };
in
"${src}/examples/eks-fleet/manifests.nix"
