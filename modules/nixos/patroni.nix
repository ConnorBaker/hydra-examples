{
  hydra,
  settings,
  name,
  interface ? if settings ? provider then "eth0" else "ens5",
}:
{ lib, pkgs, ... }:
let
  members = lib.mapAttrs (_: node: node.ip) (
    lib.filterAttrs (_: node: node.role == "database") settings.nodes
  );
  # Native deployments supply physical nodes only. Resolve evaluator HBA
  # lanes with the same checked grouping used by the application modules.
  clients =
    if settings ? provider then
      (import ../ec2/inventory.nix {
        inherit lib;
        inherit (hydra.lib) groupedPostgres;
        deployment = settings;
      }).inventory.hosts
    else
      lib.filterAttrs (_: node: node.role != "database") settings.nodes;
  inherit (clients) control1 control2;
  # Keep the receiver out of the application inventory. The guest fixture
  # supplies it directly as a client instead. Remove controls by name so
  # the upstream distinct-address check still sees any IP aliases.
  extraClients =
    lib.attrValues (
      removeAttrs clients [
        "control1"
        "control2"
      ]
    )
    ++ lib.optional (settings ? receiver_ipv4) {
      role = "receiver";
      ip = settings.receiver_ipv4;
    };
  db = hydra.lib.groupedHA (
    members
    // {
      inherit hydra interface;
      first = control1.ip;
      second = control2.ip;
      extraClients = map (client: client.ip) extraClients;
      # No virtual IP is installed; only the upstream database roles are used.
      virtualIP = if settings ? provider then "10.0.0.0" else "10.42.0.99";
      authority = "${settings.provider or "aws"}-hydra";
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
  bootstrap = pkgs.writeShellScript "hydra-grouped-bootstrap" ''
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
      ++ lib.optionals (node.ip == control1.ip) [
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
  ];
in
assert lib.assertMsg (
  builtins.isAttrs (settings.static_fleet or null)
  && !(settings ? execution)
  && (settings.nodes.control1.role or null) == "control"
  && (settings.nodes.control2.role or null) == "control"
) "Patroni requires a grouped fleet with control1 and control2";
assert lib.assertMsg (
  lib.count (node: node.role == "receiver") extraClients <= 1
) "Expected at most one independent receiver";
{
  imports = [ db.${name} ];
  environment.systemPackages = [ readiness ];

  services.patroni.settings = {
    # Clients need GET /primary for HAProxy, never the write/admin API.
    restapi.allowlist = lib.attrValues members;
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
        ++ lib.concatMap access (
          [
            control1
            control2
          ]
          ++ extraClients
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
