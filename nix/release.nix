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
    readonly CLI_SYSTEM=${pkgs.stdenv.hostPlatform.system}
  ''
  + builtins.readFile ../scripts/release-manifest.sh;
}
