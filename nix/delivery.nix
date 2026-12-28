{ pkgs }:
let
  python = pkgs.python3.withPackages (p: [
    p.azure-identity
    p.azure-servicebus
    p.google-auth
    p.google-cloud-pubsub
  ]);
  program = pkgs.linkFarm "cloud-delivery-python" {
    "__main__.py" = ../examples/managed-ec2/cloud_delivery.py;
    "grouped.py" = ../examples/managed-ec2/grouped.py;
    "runner.py" = ../modules/hydra/runner.py;
    "queue-policy.json" = ../examples/managed-ec2/queue-policy.json;
  };
in
pkgs.writeShellApplication {
  name = "cloud-delivery";
  text = ''
    # Do not inherit emulator, proxy, credential or metadata endpoint overrides.
    bundle="''${SSL_CERT_FILE:-${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt}"
    [[ -r "$bundle" && -s "$bundle" ]]
    exec ${pkgs.coreutils}/bin/env -i SSL_CERT_FILE="$bundle" ${python}/bin/python3 -IB ${program} "$@"
  '';
}
