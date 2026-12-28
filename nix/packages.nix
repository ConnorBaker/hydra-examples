{
  pkgs,
  hydra,
  system,
}:
let
  inherit (pkgs) lib;
  services = hydra.packages.${system};
  # Same binaries on both machines. The public initializer retains the
  # greeting job and provisions the journal and controller/worker bindings.
  two-hosts = pkgs.buildEnv {
    name = "hydra-two-hosts";
    paths = [
      services.hydra-init-two-hosts
      services.hydra-evaluator-worker
      services.hydra-realization-worker
      (hydra.lib.mkLocalHydra {
        inherit system;
        scheduler = true;
      })
    ];
    pathsToLink = [ "/bin" ];
  };
in
{
  inherit two-hosts;
  cloud-delivery = import ./delivery.nix { inherit pkgs; };
  two-hosts-image = import ../examples/two-hosts/image.nix { inherit pkgs two-hosts; };
}
// lib.optionalAttrs (system == "x86_64-linux") {
  eks-fleet-image = import ../examples/eks-fleet/image.nix { inherit hydra pkgs; };
  eks-fleet-worker-image = services.hydra-managed-warm-worker-postgres-pod-image;
}
