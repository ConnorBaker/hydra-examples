# Opt-in only. Realize and root the matching tests/catalog.nix sources first.
{
  consumer,
  system ? "x86_64-linux",
}:
let
  inherit (consumer.inputs.recipes.inputs) hydra nixpkgs;
  inherit (import ../catalog.nix { inherit consumer system; }) workload;
in
builtins.seq workload (
  import ./. {
    inherit hydra workload;
    pkgs = nixpkgs.legacyPackages.${system};
  }
)
