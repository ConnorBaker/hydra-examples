# Run on a separate trusted VM with just the cache reader identity attached.
{ pkgs }:
pkgs.writeShellApplication {
  name = "cloud-cache";
  runtimeInputs = [ pkgs.coreutils ];
  inheritPath = false;
  text = ''
    readonly NIX=${pkgs.nix}/bin/nix GATEWAY=${../modules/hydra/cache-gateway.nix}
    readonly EMPTY=${pkgs.emptyDirectory} LIB=${pkgs.path + "/lib"}
    readonly RCLONE=${pkgs.lib.getExe pkgs.rclone} CA=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt
  ''
  + builtins.readFile ../scripts/cloud-cache.sh;
}
