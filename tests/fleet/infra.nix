# Isolated, disposable VM fixtures only. The TLS key and passwords are NOT
# production secrets. Never import these settings into a deployment module.
{ pkgs }:
let
  inherit (pkgs) lib;
  adminPassword = "admin-pass-k3s-01";
  passwords = {
    control = "ctrl-pass\\with'chars-k3s";
    worker = "work-pass\\with'chars-k3s";
    eval-a = "evala-pass\\with'chars-k3s";
    eval-b = "evalb-pass\\with'chars-k3s";
  };
  tlsCerts =
    pkgs.runCommand "hydra-k3s-rds-tls"
      {
        nativeBuildInputs = [ pkgs.openssl ];
      }
      ''
        mkdir -p "$out"
        openssl req -new -x509 -newkey rsa:2048 -noenc -sha256 -days 365 \
          -subj "/CN=Hydra K3s Test RDS CA" \
          -addext "basicConstraints=critical,CA:TRUE" \
          -addext "keyUsage=critical,keyCertSign,cRLSign" \
          -keyout "$out/ca.key" -out "$out/ca.pem"
        openssl req -new -newkey rsa:2048 -noenc \
          -subj "/CN=rds.hydra.internal" \
          -keyout "$out/server.key" -out "$TMPDIR/server.csr"
        cat > "$TMPDIR/ext.cnf" <<'EXT'
        subjectAltName=DNS:rds.hydra.internal,DNS:infra
        extendedKeyUsage=serverAuth
        EXT
        openssl x509 -req -in "$TMPDIR/server.csr" \
          -CA "$out/ca.pem" -CAkey "$out/ca.key" -CAcreateserial \
          -days 365 -sha256 -extfile "$TMPDIR/ext.cnf" \
          -out "$out/server.crt"
        rm -f "$out/ca.key" "$out/ca.srl"
      '';

  garagePort = 3900;
  garageRegion = "us-east-2";
  garageBucket = "hydra-fleet-cache";
  garageControl = pkgs.writeShellApplication {
    name = "hydra-k3s-garage";
    inheritPath = false;
    runtimeInputs = [
      pkgs.coreutils
      pkgs.curl
      pkgs.garage_2
      pkgs.gawk
    ];
    text = ''
      dir=/run/hydra-garage
      bucket=${lib.escapeShellArg garageBucket}
      region=${lib.escapeShellArg garageRegion}
      api="http://127.0.0.1:${toString garagePort}"
    ''
    + builtins.readFile ./garage.sh;
  };
  garage = {
    networking.firewall.allowedTCPPorts = [ garagePort ];
    environment.systemPackages = [ garageControl ];
    services.garage = {
      enable = true;
      package = pkgs.garage_2;
      settings = {
        replication_factor = 1;
        db_engine = "sqlite";
        rpc_bind_addr = "127.0.0.1:3901";
        rpc_public_addr = "127.0.0.1:3901";
        rpc_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        s3_api = {
          s3_region = garageRegion;
          api_bind_addr = "0.0.0.0:${toString garagePort}";
          root_domain = ".s3.garage";
        };
      };
    };
  };
in
{
  inherit
    adminPassword
    passwords
    garage
    garagePort
    garageRegion
    garageBucket
    tlsCerts
    ;
  # Same restricted role and published grant for both disposable receivers.
  receiver =
    {
      grant,
      databases,
      writer,
      pgServiceConf,
    }:
    let
      password = "receiver-vm-test";
    in
    {
      grants = ''
        CREATE ROLE hydra_receiver LOGIN NOINHERIT PASSWORD '${password}';
        ALTER ROLE hydra_receiver SET default_transaction_read_only = on;
      ''
      + lib.concatMapStrings (db: ''
        \connect ${db}
        \i ${grant}
      '') databases;
      service = pgServiceConf {
        inherit writer databases password;
        user = "hydra_receiver";
      };
    };
  writer = "rds.hydra.internal"; # SAN on the disposable certificate
  infra = { nodes, ... }: {
    networking.hosts.${nodes.infra.networking.primaryIPAddress} = [ "rds.hydra.internal" ];
    virtualisation = {
      memorySize = 2048;
      cores = 2;
      diskSize = 6144;
    };
    networking.firewall.allowedTCPPorts = [ 5432 ];
    systemd.tmpfiles.rules = [
      "d /var/lib/postgresql/tls 0700 postgres postgres -"
    ];
    systemd.services.postgresql.preStart = lib.mkBefore ''
      cp -f ${tlsCerts}/server.crt /var/lib/postgresql/tls/server.crt
      cp -f ${tlsCerts}/server.key /var/lib/postgresql/tls/server.key
      chmod 0644 /var/lib/postgresql/tls/server.crt
      chmod 0600 /var/lib/postgresql/tls/server.key
    '';
    services.postgresql = {
      enable = true;
      package = pkgs.postgresql;
      enableTCPIP = true;
      initialScript = pkgs.writeText "test-admin.sql" ''
        \set ON_ERROR_STOP on
        CREATE ROLE hydra_admin LOGIN CREATEDB CREATEROLE PASSWORD '${adminPassword}';
      '';
      settings = {
        ssl = "on";
        ssl_cert_file = "/var/lib/postgresql/tls/server.crt";
        ssl_key_file = "/var/lib/postgresql/tls/server.key";
        password_encryption = "scram-sha-256";
        max_connections = 200;
      };
      authentication = lib.mkForce ''
        local all postgres peer
        hostssl all all 0.0.0.0/0 scram-sha-256
        hostssl all all ::/0 scram-sha-256
      '';
    };
    imports = [ garage ];
    environment.systemPackages = [
      (pkgs.writeShellApplication {
        name = "check-db-access";
        runtimeInputs = [ pkgs.postgresql ];
        runtimeEnv = {
          PGSSLMODE = "verify-full";
          PGSSLROOTCERT = "${tlsCerts}/ca.pem";
          PGPASSWORD = adminPassword;
          DB_PASSWORDS = pkgs.linkFarm "guest-passwords" (
            lib.mapAttrs' (
              role: value: lib.nameValuePair "db-password-${role}" (pkgs.writeText role value)
            ) passwords
          );
        };
        text = builtins.readFile ./access.sh;
      })
    ];
  };

}
