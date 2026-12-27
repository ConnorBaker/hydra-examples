# The two deployable images. Opt-in integration targets live in fixtures.nix.
{
  pkgs,
  hydra,
  system,
}:
{
  eks-fleet-image = import ../examples/eks-fleet/image.nix { inherit hydra pkgs; };
  eks-fleet-worker-image = hydra.packages.${system}.hydra-managed-warm-worker-postgres-pod-image;
}
