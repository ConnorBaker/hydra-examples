{ lib, pkgs }:
let
  publisher = pkgs.writeShellScriptBin "hydra-cache-publisher" ''
    exec ${lib.getExe pkgs.python3} ${../aws/cache/publish.py} --nix ${lib.getExe pkgs.nix} "$@"
  '';
  buildClient =
    mode:
    pkgs.writeShellScriptBin "hydra-nix-publish" ''
      exec ${lib.getExe publisher} build ${lib.escapeShellArgs mode} -- "$@"
    '';
  socket = "/run/hydra-cache/publish.sock";
in
{
  inherit publisher socket;
  managed = buildClient [
    "--socket"
    socket
  ];
  direct = buildClient [
    "--signing-key"
    "/run/hydra-cache/signing-key"
  ];
}
