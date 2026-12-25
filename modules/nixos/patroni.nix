{
  hydra,
  settings,
  name,
  interface ? "ens5",
}:
{ lib, pkgs, ... }:
let
  grouped = (settings.static_fleet or null) != null;
  first = if grouped then settings.nodes.control1.ip else settings.nodes.front1.ip;
  second = if grouped then settings.nodes.control2.ip else settings.nodes.front2.ip;
  members = lib.mapAttrs (_: node: node.ip) (
    lib.filterAttrs (_: node: node.role == "database") settings.nodes
  );
  clients = lib.attrValues (
    lib.mapAttrs (_: node: node.ip) (lib.filterAttrs (_: node: node.role != "database") settings.nodes)
  );
  db = import (hydra + "/examples/nixos-ha/automatic") (
    members
    // {
      inherit
        hydra
        first
        second
        interface
        ;
      extraClients = lib.subtractLists [ first second ] clients;
      # No virtual IP is installed; only the upstream database roles are used.
      virtualIP = "10.42.0.99";
      authority = "aws-hydra";
      environmentFiles = {
        PATRONI_SUPERUSER_PASSWORD = "/run/hydra-db/admin";
        PATRONI_REPLICATION_PASSWORD = "/run/hydra-db/replication";
      };
    }
  );
  # PostgreSQL can report a synchronous connection while Patroni still
  # uses '*' and has not recorded a failover candidate. Check the actual
  # replica's DCS-backed /sync status, not just the primary's SQL view.
  readiness = pkgs.writeShellApplication {
    name = "hydra-patroni-ready";
    runtimeInputs = [
      pkgs.curl
      pkgs.postgresql
    ];
    text = ''
      probe() {
        curl --noproxy '*' -fsS --max-time 3 "http://$1:8008/$2" >/dev/null
      }
      # Observe the named live standby, not a remote guess about its
      # replay state. This does not run or replace Patroni's promotion hook.
      if (( $# )); then
        if [[ $# != 2 || $1 != --standby || $2 != ${name} ]]; then
          echo 'Expected no arguments on the primary or --standby ${name} on this standby' >&2
          exit 2
        fi
        sample=$(psql -XqAtw -v ON_ERROR_STOP=1 -h /var/lib/patroni -U postgres -d postgres <<'SQL'
        WITH sample AS MATERIALIZED (
          SELECT pg_is_in_recovery() AS replica, pg_is_wal_replay_paused() AS paused,
                 pg_last_wal_replay_lsn() AS replay, pg_last_wal_receive_lsn() AS received,
                 EXISTS (SELECT FROM pg_stat_wal_receiver WHERE status = 'streaming') AS streaming
        )
        SELECT replica AND NOT paused AND streaming AND replay >= received,
               replica, paused, replay, received, streaming FROM sample;
      SQL
        )
        if [[ $sample != 't|'* ]]; then
          echo "${name} not ready (ok|replica|paused|replay|received|streaming): $sample" >&2
          exit 1
        fi
        probe ${members.${name}} sync
        echo "$sample"
        exit 0
      fi
      probe ${members.${name}} primary
      sync=$(psql -XqAtw -v ON_ERROR_STOP=1 -h /var/lib/patroni -U postgres -d postgres <<'SQL'
      SELECT application_name FROM pg_stat_replication
      WHERE NOT pg_is_in_recovery() AND state='streaming' AND sync_state='sync'
        AND replay_lsn >= flush_lsn
        AND current_setting('synchronous_standby_names') <> '*'
        AND current_setting('synchronous_commit')='remote_apply';
      SQL
      )
      case "$sync" in
        ${lib.concatStringsSep "\n" (
          lib.mapAttrsToList (node: ip: "${node}) probe ${ip} sync ;;") (removeAttrs members [ name ])
        )}
        *) echo 'Expected one named synchronous standby' >&2; exit 1;;
      esac
      echo "$sync"
    '';
  };
  # The DBA enables this login only for the operator's fresh bootstrap.
  # Do not install a second long-lived administrator password on all hosts.
  groupedBootstrap = pkgs.writeShellScript "hydra-grouped-bootstrap" ''
    exec ${pkgs.postgresql}/bin/psql -X -q -v ON_ERROR_STOP=1 "$1" \
      -c 'CREATE ROLE hydra_admin NOLOGIN CREATEDB CREATEROLE'
  '';
  access =
    node:
    let
      allow = db: role: "hostssl ${db} ${role} ${node.ip}/32 scram-sha-256";
    in
    if node.role == "control" then
      [
        (allow "source_a,source_b,ledger_a,ledger_b,managed" "hydra_control")
        (allow "source_a,source_b,ledger_a,ledger_b,managed,journal_a,journal_b" "hydra_observer")
      ]
      ++ lib.optionals (node.ip == first) [
        # The operator connects through the first control's loopback proxy
        # for fresh bootstrap, application login probes and pre-grant reads.
        (allow "postgres,managed" "hydra_admin")
        (allow "managed" "hydra_worker")
        (allow "journal_a" "hydra_eval_a")
        (allow "journal_b" "hydra_eval_b")
      ]
    else if node.role == "worker" then
      [ (allow "managed" "hydra_worker") ]
    else if node.role == "receiver" then
      # Optional independent client; no receiver or grants by default.
      [ (allow "source_a,source_b,ledger_a,ledger_b,managed" "hydra_receiver") ]
    else if node.role == "evaluator" then
      [ (allow "journal_${node.lane}" "hydra_eval_${node.lane}") ]
    else
      [ ];
  secrets = [
    "server.crt"
    "server.key"
    "admin"
    "replication"
  ]
  ++ lib.optional (!grouped) "app-password";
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
  environment.systemPackages = lib.optional grouped readiness;

  services.patroni.settings = {
    bootstrap.post_bootstrap = lib.mkForce (toString (if grouped then groupedBootstrap else bootstrap));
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
        ++ (
          if grouped then
            lib.concatMap access (lib.attrValues settings.nodes)
          else
            map (address: "hostssl hydra hydra ${address}/32 scram-sha-256") clients
        )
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
      for file in ${lib.escapeShellArgs secrets}; do
        install -m 0600 -o patroni "/var/lib/hydra-secrets/$file" "/run/hydra-db/$file"
      done
    '';
  };
}
