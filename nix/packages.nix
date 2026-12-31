{
  pkgs,
  hydra,
  system,
  workload ? null,
}:
let
  inherit (pkgs) lib;
  services = hydra.packages.${system};
in
{
  recipes-manifest = import ./release.nix { inherit pkgs; };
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
        client = pkgs.linkFarm "cloud-receiver" (
          {
            "__main__.py" = ../examples/ec2-receiver/recover.py;
            "runner.py" = ../modules/hydra/runner.py;
          }
          // lib.optionalAttrs (workload != null) {
            "workload.json" = pkgs.writeText "workload.json" (builtins.toJSON workload);
          }
        );
      in
      ''exec ${pkgs.python3}/bin/python3 -IB ${client} "$@"'';
  };
  cloud-delivery = import ./delivery.nix { inherit pkgs workload; };
}
// lib.optionalAttrs (system == "x86_64-linux") {
  cloud-cache-image = pkgs.dockerTools.buildLayeredImage {
    name = "hydra-native-cache";
    tag = "example";
    contents = [
      (import ../modules/hydra/native-cache.nix { inherit pkgs; })
      pkgs.curl
      pkgs.bash
      pkgs.dockerTools.fakeNss
    ];
    config = {
      Entrypoint = [ "/bin/native-cache" ];
      User = "1000:1000";
    };
  };
  cloud-delivery-image = import ./delivery.nix {
    inherit pkgs workload;
    image = true;
  };
  cloud-fleet-image = services.hydra-portable-fleet-controller-image;
  eks-fleet-image = services.hydra-fleet-controller-image;
  eks-fleet-worker-image = services.hydra-fleet-worker-image;
}
