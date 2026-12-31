{ pkgs }:
pkgs.writeShellApplication {
  name = "recipes-manifest";
  inheritPath = false;
  runtimeInputs = with pkgs; [
    coreutils
    gitMinimal
    jq
    nix
  ];
  text = ''
    readonly LOCK_SHA256=${builtins.hashFile "sha256" ../flake.lock}
  ''
  + builtins.readFile ../scripts/release-manifest.sh;
}
