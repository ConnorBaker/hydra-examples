# Isolated, disposable VM fixtures only. The TLS key and passwords are NOT
# production secrets. Never import these settings into a deployment module.
{ pkgs }:
let
  inherit (pkgs) lib;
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
      umask 077

      read_field() {
        awk -v key="$2" '$1 == key {print $3}' "$dir/$1"
      }

      obj_req() {
        local role=$1 object=$2
        shift 2
        local url="$api/$bucket/$object"
        if [[ "$role" == anonymous ]]; then
          curl -q -sS --max-time 30 "$@" "$url"
        else
          printf 'user = "%s:%s"\n' "$(read_field "$role" aws_access_key_id)" \
            "$(read_field "$role" aws_secret_access_key)" |
            curl -q -sS --max-time 30 --config - --aws-sigv4 "aws:amz:$region:s3" "$@" "$url"
        fi
      }

      obj_status() {
        obj_req "$@" --output /dev/null --write-out '%{http_code}'
      }

      create_key() {
        local role=$1
        shift
        garage key create "$role" | awk '
          BEGIN {print "[default]"}
          /^Key ID:/ {print "aws_access_key_id = " $NF}
          /^Secret key:/ {print "aws_secret_access_key = " $NF}
        ' > "$dir/$role"
        test -n "$(read_field "$role" aws_access_key_id)"
        test -n "$(read_field "$role" aws_secret_access_key)"
        garage bucket allow "$bucket" --key "$role" "$@"
      }

      case "$1" in
        provision)
          mkdir -p "$dir"
          node=$(garage node id -q)
          garage layout assign "''${node:0:16}" -z test -c 1G
          garage layout apply --version 1
          garage bucket create "$bucket"
          create_key publisher --read --write
          create_key receiver --read
          ;;
        credentials)
          cat "$dir/$2"
          ;;
        check-anonymous)
          test "$(obj_status anonymous "$2")" = 403
          ;;
        read-receiver)
          obj_req receiver "$2" --fail
          ;;
        check-receiver-missing)
          test "$(obj_status receiver "$2")" = 404
          ;;
        check-receiver-write)
          test "$(obj_status receiver reader-probe --request PUT --data-binary probe)" = 403
          ;;
        *) exit 2 ;;
      esac
    '';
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
    garage
    garagePort
    garageRegion
    garageBucket
    tlsCerts
    ;
  writer = "rds.hydra.internal"; # SAN on the disposable certificate
  passwords = {
    control = "ctrl-pass\\with'chars-k3s";
    worker = "work-pass\\with'chars-k3s";
    eval-a = "evala-pass\\with'chars-k3s";
    eval-b = "evalb-pass\\with'chars-k3s";
  };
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
      pkgs.postgresql
    ];
  };

}
