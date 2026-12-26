{
  pkgs,
  # The flake supplies the two real packaged commands. Standalone callers
  # need no flake source: none of the dispatch controls enter flake eval.
  appsPkg ? import ../../nix/apps.nix {
    inherit pkgs;
    source = "/unused";
  },
  ...
}:
let
  inherit (pkgs) lib;
  fixture = pkgs.writeText "fleet-contract.json" (
    builtins.toJSON (import ./projection.nix { inherit lib; })
  );
  entry = pkgs.writeText "fleet-image-entrypoint" (import ./entrypoint.nix { inherit lib; });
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
      ${import ../../nix/eks-renderer.nix { inherit lib; }} ${pkgs.path}/lib ${entry}
    # The fixed API uses demo/hello and an independent run/epoch contract.
    mkdir fixed
    (cd fixed; bash ${../ec2/fixed-smoke.sh} ${lib.getExe appsPkg.deployEc2})
    bash ${./command.sh} ${lib.getExe appsPkg.deployEc2}
    mkdir cli
    cd cli
    bash ${./cli.sh} ${lib.getExe appsPkg.deployEc2} ${lib.getExe appsPkg.deployEksFleet}
    touch "$out"
  ''
