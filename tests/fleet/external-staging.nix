# Signed staging outside the cluster for the optional K3s load test. Neither
# the signer nor this directory is accessible through a Kubernetes volume.
{ pkgs, tlsCerts }:
let
  job = import ../../modules/hydra/demo-job.nix { inherit pkgs; };
  inherit (pkgs) lib;
in
{
  virtualisation = {
    writableStore = true;
    writableStoreUseTmpfs = false;
  };
  networking.firewall.allowedTCPPorts = [ 8443 ];
  services.nginx = {
    enable = true;
    commonHttpConfig = "log_format staging '$remote_addr $request_method $uri $status';";
    virtualHosts.infra = {
      # listen.ssl selects the socket; onlySSL also emits the certificate.
      onlySSL = true;
      listen = [
        {
          addr = "0.0.0.0";
          port = 8443;
          ssl = true;
        }
      ];
      sslCertificate = "${tlsCerts}/server.crt";
      sslCertificateKey = "${tlsCerts}/server.key";
      root = "/var/lib/staging";
      extraConfig = "access_log /var/log/nginx/staging.log staging;";
    };
  };
  systemd.services.hydra-test-inputs = {
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      StateDirectory = "hydra-test-inputs";
      StateDirectoryMode = "0700";
    };
    path = [
      pkgs.nix
      pkgs.coreutils
    ];
    script = ''
      set -euo pipefail
      cd "$STATE_DIRECTORY"
      export NIX_CONFIG='experimental-features = nix-command
      substitute = false'
      if ! test -s key; then
        nix key generate-secret --key-name external-staging-1 > key
      fi
      nix key convert-secret-to-public < key > key.pub
      install -d -m0755 /var/lib/staging
      target="file:///var/lib/staging?secret-key=$STATE_DIRECTORY/key&compression=none"
      ${lib.concatMapStringsSep "\n" (i: ''
        nix-instantiate ${job "load-${toString i}"} -A ci.job --add-root "$PWD/load-${toString i}.drv"
      '') (lib.range 0 10)}
      nix copy --derivation --to "$target" ./*.drv
      nix copy --to "$target" ${pkgs.bash} ${pkgs.coreutils}
    '';
  };
}
