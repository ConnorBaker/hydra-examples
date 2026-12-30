{
  pkgs,
  hydra,
  system,
}:
let
  inherit (pkgs) lib;
  services = hydra.packages.${system};
in
{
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
    inherit pkgs;
    image = true;
  };
  cloud-fleet-image = services.hydra-portable-fleet-controller-image;
  eks-fleet-image = services.hydra-fleet-controller-image;
  eks-fleet-worker-image = services.hydra-fleet-worker-image;
}
