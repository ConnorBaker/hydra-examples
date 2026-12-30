{ pkgs }:
let
  python = pkgs.python3.withPackages (p: [
    p.aiohttp
    p.azure-identity
    p.google-auth
    p.requests
  ]);
in
pkgs.writeShellApplication {
  name = "native-cache";
  inheritPath = false;
  passthru = { inherit python; };
  text = ''
    exec ${pkgs.coreutils}/bin/env -i HOME=${pkgs.emptyDirectory} \
      SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt \
      ${python}/bin/python3 -IB ${./native_cache.py} "$@"
  '';
}
