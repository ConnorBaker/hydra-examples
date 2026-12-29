{
  pkgs,
  apps,
  hydra,
}:
let
  inherit (pkgs) lib;
  inherit
    (import ../../nix/eks-renderer.nix {
      inherit lib;
      inherit (hydra.lib) groupedPostgres groupedKubernetes;
    })
    renderer
    ;
  fixture = pkgs.writeText "fleet-contract.json" (
    builtins.toJSON (import ./projection.nix { inherit lib hydra renderer; })
  );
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
    FLEET_OBJECT=${hydra.lib.groupedJSON} bash ${./staged.sh} ${fixture} ${../../examples/eks-fleet/installation.sh} \
      ${renderer} ${pkgs.path}/lib
    python3 -B ${./.}/verify.py ${fixture} ${../../modules/nixos/install_role.py}
    bash ${./command.sh} ${apps.deploy-ec2.program}
    mkdir cli
    cd cli
    bash ${./cli.sh} ${apps.deploy-ec2.program} ${apps.deploy-eks-fleet.program} ${apps.check-ec2-termination.program}
    touch "$out"
  ''
