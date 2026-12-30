# Run on a separate trusted VM with just the cache reader identity attached.
{ pkgs }:
pkgs.writeShellApplication {
  name = "cloud-cache";
  runtimeInputs = [ pkgs.coreutils ];
  inheritPath = false;
  text = ''
    readonly NIX=${pkgs.nix}/bin/nix GATEWAY=${../modules/hydra/cache-gateway.nix}
    readonly EMPTY=${pkgs.emptyDirectory} LIB=${pkgs.path + "/lib"}
    readonly NATIVE=${pkgs.lib.getExe (import ../modules/hydra/native-cache.nix { inherit pkgs; })}
  ''
  + builtins.readFile ../scripts/cloud-cache.sh;
}
