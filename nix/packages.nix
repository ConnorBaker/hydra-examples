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
  grouped-chart = services.hydra-grouped-chart;
  receiver-grants = pkgs.writeText "hydra-receiver-grants.sql" (
    builtins.readFile hydra.lib.fleetReceiverGrants
  );
  cloud-cache = import ./cloud-cache.nix { inherit pkgs; };
  cloud-recover = pkgs.writeShellApplication {
    name = "cloud-recover";
    runtimeInputs = [
      services.hydra-managed-warm-issuer-postgres
      pkgs.nix
      pkgs.postgresql
    ];
    text =
      let
        client = pkgs.linkFarm "cloud-receiver" {
          "__main__.py" = ../examples/ec2-receiver/recover.py;
          "runner.py" = ../modules/hydra/runner.py;
        };
      in
      ''exec ${pkgs.python3}/bin/python3 -IB ${client} "$@"'';
  };
  cloud-delivery = import ./delivery.nix { inherit pkgs; };
  two-hosts-image = import ../examples/two-hosts/image.nix { inherit pkgs two-hosts; };
}
// lib.optionalAttrs (system == "x86_64-linux") {
  cloud-fleet-image = services.hydra-portable-fleet-controller-image;
  eks-fleet-image = services.hydra-fleet-controller-image;
  eks-fleet-worker-image = services.hydra-fleet-worker-image;
}
