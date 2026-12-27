# Resolve acceptance-only targets against the checked flake's inputs and products.
root:
let
  inherit (root.inputs) hydra nixpkgs;
  pkgs = nixpkgs.legacyPackages.x86_64-linux;
in
import ../../nix/fixtures.nix {
  inherit pkgs hydra nixpkgs;
  images = root.packages.x86_64-linux;
  appsPkg = import ../../nix/apps.nix {
    inherit pkgs;
    source = root.outPath;
  };
}
