{
  hydra,
  settings,
  name,
}:
{ lib, pkgs, ... }:
let
  members = lib.mapAttrs (_: node: node.ip) (
    lib.filterAttrs (_: node: node.role == "database") settings.nodes
  );
  clients = lib.attrValues (
    lib.mapAttrs (_: node: node.ip) (lib.filterAttrs (_: node: node.role != "database") settings.nodes)
  );
  db = import (hydra + "/examples/nixos-ha/automatic") (
    members
    // {
      inherit hydra;
      first = settings.nodes.front1.ip;
      second = settings.nodes.front2.ip;
      virtualIP = "10.42.0.99";
      interface = "ens5";
      authority = "aws-hydra";
      environmentFiles = {
        PATRONI_SUPERUSER_PASSWORD = "/run/hydra-db/admin";
        PATRONI_REPLICATION_PASSWORD = "/run/hydra-db/replication";
      };
    }
  );
  bootstrap = pkgs.writeShellScript "hydra-postgres-bootstrap" ''
    set -eu
    password=$(cat /run/hydra-db/app-password)
    case "$password" in *[!0-9a-f]*|"") exit 1;; esac
    HYDRA_APP_PASSWORD="$password" ${pkgs.postgresql}/bin/psql -X -q -v ON_ERROR_STOP=1 "$1" <<'SQL'
    \getenv app_password HYDRA_APP_PASSWORD
    SELECT format('CREATE ROLE hydra LOGIN PASSWORD %L', :'app_password')
    WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hydra')
    \gexec
    SELECT 'CREATE DATABASE hydra OWNER hydra'
    WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'hydra')
    \gexec
    REVOKE ALL ON DATABASE hydra FROM PUBLIC;
    SQL
  '';
in
{
  imports = [ db.${name} ];

  services.patroni.settings = {
    bootstrap.post_bootstrap = lib.mkForce (toString bootstrap);
    postgresql = {
      parameters = {
        ssl = "on";
        ssl_cert_file = "/run/hydra-db/server.crt";
        ssl_key_file = "/run/hydra-db/server.key";
        password_encryption = "scram-sha-256";
      };
      pg_hba = lib.mkForce (
        [ "local all postgres trust" ]
        ++ lib.concatMap (address: [
          "hostssl replication replicator ${address}/32 scram-sha-256"
          "hostssl all postgres ${address}/32 scram-sha-256"
        ]) (lib.attrValues members)
        ++ map (address: "hostssl hydra hydra ${address}/32 scram-sha-256") clients
      );
    };
  };

  systemd.services.hydra-patroni-credentials = {
    requiredBy = [ "patroni.service" ];
    before = [ "patroni.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      RuntimeDirectory = "hydra-db";
      RuntimeDirectoryMode = "0750";
      User = "root";
      Group = "patroni";
    };
    script = ''
      for file in server.crt server.key app-password admin replication; do
        install -m 0600 -o patroni "/var/lib/hydra-secrets/$file" "/run/hydra-db/$file"
      done
    '';
  };
}
