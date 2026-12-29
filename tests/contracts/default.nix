{
  pkgs,
  apps,
  profiles,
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
  # The two original profiles are independent of these installation replies.
  # Check their frozen hashes here even when building only fleet-contracts.
  hashes = lib.importJSON ../baseline/profiles.json;
  frozen =
    name:
    let
      profile = profiles.${name};
    in
    assert builtins.hashString "sha256" (builtins.toJSON profile) == hashes.${name};
    lib.concatMap (part: profile.${part}.items) [
      "foundation"
      "evals"
      "builders"
      "control"
    ];
  fixture = pkgs.writeText "fleet-contract.json" (
    builtins.toJSON (
      (import ./projection.nix { inherit lib hydra renderer; })
      // {
        reference.paired = frozen "noexternal-noload-noshared";
        reference.shared = frozen "noexternal-noload-shared";
      }
    )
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
