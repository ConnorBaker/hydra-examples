{
  description = "A catalog built by two independently scheduled Hydra jobs";
  inputs.recipes.url = "github:ConnorBaker/hydra-recipes";
  outputs =
    { recipes, ... }:
    let
      site = recipes.lib.mkSite (import ./project.nix);
    in
    {
      inherit (site) packages apps nixosModules;
      # This is a local preflight, not a change to the x86_64 deployment.
      devShells = recipes.inputs.nixpkgs.lib.genAttrs [ "x86_64-linux" "aarch64-linux" ] (
        system:
        let
          pkgs = recipes.inputs.nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShell {
            packages = [
              pkgs.nix
              pkgs.jq
              recipes.inputs.hydra.packages.${system}.hydra-iets
            ];
          };
        }
      );
      lib = {
        inherit (site)
          identity
          lanes
          mkVmFleet
          mkReceiver
          mkKubernetes
          ;
      };
    };
}
