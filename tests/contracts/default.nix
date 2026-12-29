{
  pkgs,
  apps,
  hydra,
}:
let
  inherit (pkgs) lib;
  inherit (import ../../nix/eks-renderer.nix { inherit lib; }) renderer;
  fixture = pkgs.writeText "fleet-contract.json" (
    builtins.toJSON (import ./projection.nix { inherit lib hydra; })
  );
  entry = pkgs.writeText "fleet-image-entrypoint" (import ./entrypoint.nix { inherit lib hydra; });
in
pkgs.runCommand "hydra-fleet-contracts"
  {
    nativeBuildInputs = [
      pkgs.python3
      pkgs.jq
      pkgs.nix
    ];
  }
  ''
    set -euo pipefail
    umask 077
    python3 -B ${./.}/verify.py ${fixture} ${../../modules/nixos/install_role.py} ${entry}
    FLEET_OBJECT=${../../examples/eks-fleet/fleet-object.jq} bash ${./.}/staged.sh ${fixture} ${../../examples/eks-fleet/installation.sh} \
      ${renderer} ${pkgs.path}/lib ${entry}
    bash ${./command.sh} ${apps.deploy-ec2.program}
    mkdir cli
    cd cli
    bash ${./cli.sh} ${apps.deploy-ec2.program} ${apps.deploy-eks-fleet.program} ${apps.check-ec2-termination.program}
    touch "$out"
  ''
