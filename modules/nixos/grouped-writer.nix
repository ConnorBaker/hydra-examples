# Keep the TLS connection end to end. Only the TCP destination changes on
# promotion; libpq still verifies the logical writer name on every backend.
{
  hydra,
  databases,
  writer,
}:
{ lib, ... }:
{
  networking.hosts."127.0.0.1" = [ writer ];
  services.haproxy = {
    enable = true;
    config = lib.mkMerge [
      # Reset defaults after the worker's HTTP listener but before mkAfter.
      (lib.mkOrder 1200 ''
        defaults
          mode tcp
          timeout connect 2s
          timeout client 30s
          timeout server 30s
      '')
      (import (hydra + "/examples/nixos-ha/automatic/writer-proxy.nix") {
        inherit lib;
        members = lib.mapAttrs (_: h: h.ip) databases;
      })
    ];
  };
}
