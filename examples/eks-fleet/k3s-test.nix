# End-to-end NixOS K3s VM check for examples/eks-fleet.
# Exercises the real manifests.nix, .#eks-fleet-image, .#eks-fleet-worker-image,
# bootstrap-rds.sql over TLS verify-full + SCRAM-SHA-256, CoreDNS, NetworkPolicies,
# 2-AZ service nodes + isolated builder nodes (no host Nix daemon), real Iets,
# signed staging-cache, leader-elected scaler RBAC waking both workers from 0 -> 1
# and back to 0, Garage S3 private publication, and read-only recover-cache.
{
  hydra,
  nixpkgs,
  pkgs,
  eksFleetImage,
  eksFleetWorkerImage,
}:
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  eksFleet = import ./manifests.nix { inherit lib; };

  fleetRef = "docker.io/library/${eksFleetImage.imageName}:${eksFleetImage.imageTag}";
  workerRef = "docker.io/library/${eksFleetWorkerImage.imageName}:${eksFleetWorkerImage.imageTag}";

  workerDockerArchive =
    pkgs.runCommand "hydra-eks-fleet-worker-docker.tar"
      {
        nativeBuildInputs = [ pkgs.skopeo ];
      }
      ''
        skopeo --tmpdir "$TMPDIR" --insecure-policy copy \
          "oci-archive:${eksFleetWorkerImage}:${eksFleetWorkerImage.imageTag}" \
          "docker-archive:$out:${workerRef}"
      '';

  tokenFile = pkgs.writeText "hydra-k3s-token" "hydra-eks-fleet-k3s-test-token";
  registryConfig = (pkgs.formats.json { }).generate "hydra-k3s-registries.json" {
    mirrors."*".endpoint = [ "http://127.0.0.1:9" ];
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
        check-receiver-write)
          test "$(obj_status receiver reader-probe --request PUT --data-binary probe)" = 403
          ;;
        *) exit 2 ;;
      esac
    '';
  };

  # Pre-render static manifests (foundation) using eksFleet directly.
  foundationManifest = (pkgs.formats.json { }).generate "foundation.json" (
    eksFleet.mkFoundation {
      image = fleetRef;
      includeBuiltInStaging = true;
    }
  );

  # Render dynamic manifests on kube1 using the exact repo config.nix/manifests.nix
  # via nix-instantiate? No: kube1 has no network and doesn't need nix eval if we
  # pass a small Nix-backed JSON renderer OR keep pkgs.nix + source files in the VM!
  # Even cleaner: copy examples/eks-fleet/{config.nix,manifests.nix} + nixpkgs lib
  # into kube1 and evaluate with `nix eval --json` so we test the exact Nix functions!
  manifestDir = pkgs.runCommand "eks-fleet-nix" { } ''
    mkdir -p "$out"
    cp ${./config.nix} "$out/config.nix"
    cp ${./manifests.nix} "$out/manifests.nix"
  '';

  renderManifest = pkgs.writeShellApplication {
    name = "render-eks-fleet-manifest";
    runtimeInputs = [ pkgs.nix ];
    text = ''
      expr=$1
      exec nix --extra-experimental-features nix-command eval --impure --json --expr "
        let
          lib = import ${nixpkgs + "/lib"};
          f = import ${manifestDir}/manifests.nix { inherit lib; };
        in $expr
      "
    '';
  };

  renderRaw = pkgs.writeShellApplication {
    name = "render-eks-fleet-raw";
    runtimeInputs = [ pkgs.nix ];
    text = ''
      expr=$1
      exec nix --extra-experimental-features nix-command eval --impure --raw --expr "
        let
          lib = import ${nixpkgs + "/lib"};
          f = import ${manifestDir}/manifests.nix { inherit lib; };
        in $expr
      "
    '';
  };

  mkK3sNode =
    {
      name,
      role,
      zone,
      builder ? null,
      memorySize,
      cores,
      diskSize,
      images,
      withNixDaemon ? false,
    }:
    { config, nodes, ... }:
    {
      networking.hosts.${nodes.infra.networking.primaryIPAddress} = [ "rds.hydra.internal" ];
      virtualisation = {
        inherit memorySize cores diskSize;
      }
      // lib.optionalAttrs withNixDaemon {
        writableStore = true;
        writableStoreUseTmpfs = false;
        additionalPaths = [
          pkgs.bash
          pkgs.coreutils
          nixpkgs
          manifestDir
        ];
      };
      nix =
        if withNixDaemon then
          {
            enable = true;
            package = pkgs.nix;
            distributedBuilds = false;
            settings = {
              experimental-features = [
                "nix-command"
                "flakes"
              ];
              sandbox = true;
              sandbox-build-dir = "/build";
              substitute = false;
            };
          }
        else
          {
            enable = false;
          };
      systemd.tmpfiles.rules = lib.optionals withNixDaemon [
        "d /var/lib/hydra-nix 0755 root root -"
      ];
      networking.firewall = {
        allowedTCPPorts = [
          6443
          10250
        ]
        ++ lib.optionals (role == "server") [
          2379
          2380
        ];
        allowedUDPPorts = [ 8472 ];
        trustedInterfaces = [
          "cni0"
          "flannel.1"
        ];
      };
      environment.etc."rancher/k3s/registries.yaml".source = registryConfig;
      environment.systemPackages = lib.optionals (role == "server") [
        pkgs.jq
        pkgs.curl
        pkgs.nix
        renderManifest
        renderRaw
      ];
      services.k3s = {
        inherit tokenFile role;
        enable = true;
        clusterInit = role == "server";
        serverAddr = lib.optionalString (role != "server") "https://kube1:6443";
        nodeIP = config.networking.primaryIPAddress;
        extraFlags = [
          "--flannel-iface=eth1"
          "--disable-default-registry-endpoint"
          "--node-label=topology.kubernetes.io/zone=${zone}"
        ]
        ++ lib.optionals (builder != null) [
          "--node-label=hydra.io/builder=${builder}"
          "--node-taint=hydra.io/builder=${builder}:NoSchedule"
        ];
        disable = lib.optionals (role == "server") [
          "metrics-server"
          "servicelb"
          "traefik"
        ];
        images = [ config.services.k3s.package.airgap-images ] ++ images;
      };
    };
in
(import (nixpkgs + "/nixos/lib/testing-python.nix") { inherit system; }).simpleTest {
  name = "hydra-eks-fleet-k3s";

  nodes = {
    infra = { nodes, ... }: {
      networking.hosts.${nodes.infra.networking.primaryIPAddress} = [ "rds.hydra.internal" ];
      virtualisation = {
        memorySize = 2048;
        cores = 2;
        diskSize = 6144;
      };
      networking.firewall.allowedTCPPorts = [
        5432
        garagePort
      ];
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
      environment.systemPackages = [
        pkgs.postgresql
        garageControl
      ];
    };

    kube1 = mkK3sNode {
      name = "kube1";
      role = "server";
      zone = "az-a";
      memorySize = 8192;
      cores = 6;
      diskSize = 16384;
      images = [ eksFleetImage ];
      withNixDaemon = true;
    };

    kube2 = mkK3sNode {
      name = "kube2";
      role = "agent";
      zone = "az-b";
      memorySize = 8192;
      cores = 6;
      diskSize = 16384;
      images = [ eksFleetImage ];
      withNixDaemon = true;
    };

    kube3 = mkK3sNode {
      name = "kube3";
      role = "agent";
      zone = "az-a";
      builder = "worker-a";
      memorySize = 3072;
      cores = 2;
      diskSize = 12288;
      images = [ workerDockerArchive ];
      withNixDaemon = false;
    };

    kube4 = mkK3sNode {
      name = "kube4";
      role = "agent";
      zone = "az-b";
      builder = "worker-b";
      memorySize = 3072;
      cores = 2;
      diskSize = 12288;
      images = [ workerDockerArchive ];
      withNixDaemon = false;
    };
  };

  testScript = ''
    import json
    import shlex
    from datetime import timedelta

    NS = ${builtins.toJSON eksFleet.namespace}
    FLEET_REF = ${builtins.toJSON fleetRef}
    WORKER_REF = ${builtins.toJSON workerRef}
    GARAGE_BUCKET = ${builtins.toJSON garageBucket}
    GARAGE_REGION = ${builtins.toJSON garageRegion}
    GARAGE_PORT = ${toString garagePort}
    RDS_HOST = "rds.hydra.internal"
    ADMIN_PW = "admin-pass-k3s-01"
    CTRL_PW = "ctrl-pass\\with'chars-k3s"
    WORK_PW = "work-pass\\with'chars-k3s"
    EVAL_A_PW = "evala-pass\\with'chars-k3s"
    EVAL_B_PW = "evalb-pass\\with'chars-k3s"
    BOOTSTRAP_SQL = ${builtins.toJSON (builtins.readFile ./bootstrap-rds.sql)}
    TLS_CA = "${tlsCerts}/ca.pem"
    FOUNDATION_JSON = "${foundationManifest}"

    k = f"k3s kubectl -n {NS}"

    def rollout(dep, timeout=180):
        status, out = kube1.execute(f"{k} rollout status deployment/{dep} --timeout={timeout}s")
        if status != 0:
            diag = kube1.execute(
                f"{k} get pods -o wide; echo '=== DESCRIBE ==='; "
                f"{k} describe pods -l app.kubernetes.io/name={dep}; echo '=== LOGS ==='; "
                f"{k} logs -l app.kubernetes.io/name={dep} --all-containers --tail=100; echo '=== PREV LOGS ==='; "
                f"{k} logs -l app.kubernetes.io/name={dep} --all-containers --previous --tail=100"
            )[1]
            raise AssertionError(f"rollout {dep} failed:\n{out}\n{diag}")

    def wait_images(name, member, expected):
        def ready(last):
            status, out = member.execute("k3s ctr images list --quiet", timeout=timedelta(seconds=30))
            present = set(out.splitlines())
            missing = [img for img in expected if img not in present]
            if not any(img.startswith("docker.io/rancher/mirrored-pause:") for img in present):
                missing.append("docker.io/rancher/mirrored-pause")
            if last and (status or missing):
                raise AssertionError(f"{name}: status={status} missing={missing} present={sorted(present)}")
            return status == 0 and not missing
        retry(ready, timeout=timedelta(seconds=240))

    def run_helper(name, args, stdin_data="", sa="", root=False, pg_sec="hydra-postgres-control", extra_vols=None, extra_mounts=None, extra_env=None):
        sec = {"runAsUser": 0} if root else {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000}
        use_stdin = bool(stdin_data)
        container = {
            "name": name,
            "image": FLEET_REF,
            "args": args,
            "stdin": use_stdin,
            "stdinOnce": use_stdin,
            "securityContext": {"readOnlyRootFilesystem": not root},
            "volumeMounts": [
                {"name": "tmp", "mountPath": "/tmp"},
                {"name": "pg", "mountPath": "/run/hydra/postgres", "readOnly": True},
            ] + (extra_mounts or []),
        }
        if extra_env:
            container["env"] = extra_env
        spec = {
            "automountServiceAccountToken": False,
            "securityContext": sec,
            "containers": [container],
            "volumes": [
                {"name": "tmp", "emptyDir": {}},
                {"name": "pg", "secret": {"secretName": pg_sec, "defaultMode": 288}},
            ] + (extra_vols or []),
        }
        if sa:
            spec["serviceAccountName"] = sa
        ov = json.dumps({"spec": spec})
        if use_stdin:
            cmd = f"{k} run {shlex.quote(name)} --rm -i --quiet --restart=Never --image={shlex.quote(FLEET_REF)} --overrides={shlex.quote(ov)}"
            kube1.succeed(f"cat <<'EOF_HELPER_IN' > /tmp/helper-in\n{stdin_data}\nEOF_HELPER_IN")
            return kube1.succeed(f"{cmd} < /tmp/helper-in", timeout=timedelta(seconds=180))
        kube1.succeed(f"{k} delete pod {shlex.quote(name)} --ignore-not-found")
        kube1.succeed(f"{k} run {shlex.quote(name)} --restart=Never --image={shlex.quote(FLEET_REF)} --overrides={shlex.quote(ov)}")
        kube1.wait_until_succeeds(
            f"p=$({k} get pod {shlex.quote(name)} -o jsonpath='{{.status.phase}}'); [ \"$p\" = Succeeded ] || [ \"$p\" = Failed ]",
            timeout=timedelta(seconds=120),
        )
        phase = kube1.succeed(f"{k} get pod {shlex.quote(name)} -o jsonpath='{{.status.phase}}'").strip()
        out = kube1.succeed(f"{k} logs {shlex.quote(name)}")
        kube1.succeed(f"{k} delete pod {shlex.quote(name)} --ignore-not-found")
        assert phase == "Succeeded", f"{name} failed ({phase}): {out}"
        return out

    with subtest("Start infra (PostgreSQL 18 TLS + Garage S3) and bootstrap RDS SQL over verify-full"):
        infra.start()
        infra.wait_for_unit("postgresql.service", timeout=timedelta(seconds=120))
        infra.wait_for_unit("garage.service", timeout=timedelta(seconds=120))
        infra.wait_for_open_port(5432, timeout=timedelta(seconds=60))
        infra.wait_for_open_port(GARAGE_PORT, timeout=timedelta(seconds=60))

        infra.succeed(
            f"su - postgres -c \"psql -v ON_ERROR_STOP=1 -c \\\"CREATE ROLE hydra_admin LOGIN CREATEDB CREATEROLE PASSWORD '{ADMIN_PW}'\\\"\""
        )
        infra.succeed(f"cat <<'EOF_SQL' > /tmp/bootstrap-rds.sql\n{BOOTSTRAP_SQL}\nEOF_SQL")
        for _ in (1, 2):
            infra.succeed(
                f"PGHOST={RDS_HOST} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
                f"PGPASSWORD={shlex.quote(ADMIN_PW)} "
                f"HYDRA_CONTROL_PASSWORD={shlex.quote(CTRL_PW)} "
                f"HYDRA_WORKER_PASSWORD={shlex.quote(WORK_PW)} "
                f"HYDRA_EVAL_A_PASSWORD={shlex.quote(EVAL_A_PW)} "
                f"HYDRA_EVAL_B_PASSWORD={shlex.quote(EVAL_B_PW)} "
                f"psql -X -q -v ON_ERROR_STOP=1 -U hydra_admin -d postgres -f /tmp/bootstrap-rds.sql"
            )
        for role in ["hydra_control", "hydra_worker", "hydra_managed_owner", "hydra_eval_a", "hydra_eval_b"]:
            infra.fail(
                f"PGHOST={RDS_HOST} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
                f"PGPASSWORD={shlex.quote(ADMIN_PW)} psql -X -q -U hydra_admin -d postgres -c 'SET ROLE {role}'"
            )
        for db in ["source_a", "ledger_a", "source_b", "ledger_b", "managed", "journal_a", "journal_b"]:
            infra.fail(
                f"PGHOST={RDS_HOST} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
                f"PGPASSWORD={shlex.quote(ADMIN_PW)} psql -X -q -U hydra_admin -d {db} -c 'SELECT 1'"
            )
        # Verify least-privilege PostgreSQL database isolation over TLS verify-full.
        for user, pw, denied_dbs in [
            ("hydra_worker", WORK_PW, ["source_a", "ledger_a", "source_b", "ledger_b", "journal_a", "journal_b"]),
            ("hydra_eval_a", EVAL_A_PW, ["journal_b", "managed", "source_a"]),
            ("hydra_eval_b", EVAL_B_PW, ["journal_a", "managed", "source_b"]),
            ("hydra_control", CTRL_PW, ["journal_a", "journal_b"]),
        ]:
            for db in denied_dbs:
                infra.fail(
                    f"PGHOST={RDS_HOST} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
                    f"PGPASSWORD={shlex.quote(pw)} psql -X -q -U {user} -d {db} -c 'SELECT 1'"
                )
        infra.succeed("hydra-k3s-garage provision")
        pub_creds = infra.succeed("hydra-k3s-garage credentials publisher")
        recv_creds = infra.succeed("hydra-k3s-garage credentials receiver")

    with subtest("Start 4-node K3s cluster (2 service nodes + 2 isolated builder nodes)"):
        kube1.start()
        kube2.start()
        kube3.start()
        kube4.start()
        for name, m in [("kube1", kube1), ("kube2", kube2), ("kube3", kube3), ("kube4", kube4)]:
            m.wait_for_unit("k3s.service", timeout=timedelta(seconds=240))
        for m in [kube1, kube2]:
            m.wait_for_unit("nix-daemon.socket", timeout=timedelta(seconds=120))
        # Verify builder nodes have NO host Nix daemon at all.
        for m in [kube3, kube4]:
            m.succeed("test ! -S /nix/var/nix/daemon-socket/socket")

        wait_images("kube1", kube1, [FLEET_REF])
        wait_images("kube2", kube2, [FLEET_REF])
        wait_images("kube3", kube3, [WORKER_REF])
        wait_images("kube4", kube4, [WORKER_REF])

        for name in ["kube1", "kube2", "kube3", "kube4"]:
            kube1.wait_until_succeeds(
                f"k3s kubectl wait --for=condition=Ready node/{name} --timeout=5s",
                timeout=timedelta(seconds=240),
            )
        kube1.wait_until_succeeds("k3s kubectl -n kube-system get deploy/coredns", timeout=timedelta(seconds=180))
        infra_ip = kube1.succeed("getent ahostsv4 rds.hydra.internal | awk '{print $1; exit}'").strip()
        assert infra_ip, "Failed to resolve infra IP on kube1"
        server_cfg = (
            f"{RDS_HOST}:53 {{\n  hosts {{\n    {infra_ip} {RDS_HOST}\n  }}\n}}\n"
            f"infra:53 {{\n  hosts {{\n    {infra_ip} infra\n  }}\n}}\n"
        )
        coredns_custom = json.dumps({
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "coredns-custom", "namespace": "kube-system"},
            "data": {"infra.server": server_cfg},
        })
        kube1.succeed(f"cat <<'EOF_DNS' | k3s kubectl apply -f -\n{coredns_custom}\nEOF_DNS")
        kube1.succeed("k3s kubectl -n kube-system rollout restart deploy/coredns")
        kube1.succeed("k3s kubectl -n kube-system rollout status deploy/coredns --timeout=60s")

    with subtest("Create immutable secrets, apply mkFoundation, and verify highs + staging-cache"):
        kube1.succeed(f"k3s kubectl create namespace {NS}")
        kube1.wait_until_succeeds(f"{k} get serviceaccount default", timeout=timedelta(seconds=60))

        for sec_name, pg_user, pw, dbs in [
            ("hydra-postgres-control", "hydra_control", CTRL_PW, '["source_a" "ledger_a" "source_b" "ledger_b" "managed"]'),
            ("hydra-postgres-worker", "hydra_worker", WORK_PW, '["managed"]'),
            ("hydra-postgres-eval-a", "hydra_eval_a", EVAL_A_PW, '["journal_a"]'),
            ("hydra-postgres-eval-b", "hydra_eval_b", EVAL_B_PW, '["journal_b"]'),
        ]:
            conf = kube1.succeed(
                f"HYDRA_PW={shlex.quote(pw)} render-eks-fleet-raw "
                f"'f.pgServiceConf {{ writer = \"{RDS_HOST}\"; user = \"{pg_user}\"; password = builtins.getEnv \"HYDRA_PW\"; databases = {dbs}; }}'"
            )
            kube1.succeed(f"cat <<'EOF_PG' > /tmp/{sec_name}.conf\n{conf}\nEOF_PG")
            kube1.succeed(
                f"{k} create secret generic {sec_name} "
                f"--from-file=pg_service.conf=/tmp/{sec_name}.conf --from-file=ca.pem={TLS_CA} "
                f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
            )
        kube1.succeed("cat /tmp/hydra-postgres-control.conf /tmp/hydra-postgres-eval-a.conf /tmp/hydra-postgres-eval-b.conf > /tmp/hydra-postgres-bootstrap.conf")
        kube1.succeed(
            f"{k} create secret generic hydra-postgres-bootstrap "
            f"--from-file=pg_service.conf=/tmp/hydra-postgres-bootstrap.conf --from-file=ca.pem={TLS_CA}"
        )

        kube1.succeed("nix --extra-experimental-features nix-command key generate-secret --key-name k3s-cache-1 > /tmp/cache-key")
        cache_pub = kube1.succeed("nix --extra-experimental-features nix-command key convert-secret-to-public < /tmp/cache-key").strip()
        kube1.succeed(
            f"{k} create secret generic hydra-cache-key --from-file=signing-key=/tmp/cache-key "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )

        kube1.succeed("nix --extra-experimental-features nix-command key generate-secret --key-name k3s-staging-1 > /tmp/staging-key")
        staging_pub = kube1.succeed("nix --extra-experimental-features nix-command key convert-secret-to-public < /tmp/staging-key").strip()
        kube1.succeed(
            f"{k} create secret generic hydra-staging-key --from-file=signing-key=/tmp/staging-key "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )

        kube1.succeed(f"cat <<'EOF_PUB' > /tmp/pub-creds\n{pub_creds}\nEOF_PUB")
        kube1.succeed(
            f"{k} create secret generic hydra-cache-credentials --from-file=credentials=/tmp/pub-creds "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )
        kube1.succeed(f"cat <<'EOF_RECV' > /tmp/recv-creds\n{recv_creds}\nEOF_RECV")
        kube1.succeed(
            f"{k} create secret generic hydra-cache-reader-credentials --from-file=credentials=/tmp/recv-creds "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )

        kube1.succeed(f"k3s kubectl apply -f {FOUNDATION_JSON}")
        rollout("highs", 120)
        rollout("staging-cache", 60)

    with subtest("Bootstrap PostgreSQL fleet & install mutual auto-select-group rosters via eks-fleet-image"):
        sources_json = run_helper("hydra-fleet-sources", ["sources"]).strip()
        sources_obj = json.loads(sources_json)
        orig_a = sources_obj["a"]["source"]
        a_test_nix = "\n".join([
            "let",
            f"  orig = import {orig_a};",
            "in {",
            "  ci = {",
            "    a_prefix = derivation {",
            '      name = "hydra-fleet-a-prefix";',
            '      system = "x86_64-linux";',
            '      builder = "/bin/sh";',
            '      args = [ "-c" "true" ];',
            "    };",
            "    b_hold =",
            '      if builtins.pathExists "/var/lib/hydra-nix/slow-eval-a" then',
            "        let",
            "          inner = builtins.genList (i: i) 5000;",
            '          step = acc: _: builtins.foldl\' (a: _: builtins.hashString "sha256" a) acc inner;',
            "        in",
            '        builtins.seq (builtins.foldl\' step "seed" (builtins.genList (i: i) 30000)) { }',
            "      else",
            "        { };",
            "    inherit (orig.ci) job;",
            "  };",
            "}",
        ])
        for m in (kube1, kube2):
            m.succeed(f"cat <<'EOF_ATEST' > /var/lib/hydra-nix/a-test.nix\n{a_test_nix}\nEOF_ATEST")
        sources_obj["a"]["source"] = "/var/lib/hydra-nix/a-test.nix"
        sources_json = json.dumps(sources_obj)
        kube1.succeed(f"cat <<'EOF_SRC' > /tmp/sources.json\n{sources_json}\nEOF_SRC")
        boot_in = kube1.succeed(
            "HYDRA_SOURCES=/tmp/sources.json render-eks-fleet-manifest '"
            "let s = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_SOURCES\")); in {"
            " eval_a = f.evaluatorConfig { journalService = \"journal_a\"; sources = s; };"
            " eval_b = f.evaluatorConfig { journalService = \"journal_b\"; sources = s; };"
            " setup_a = f.setupAConfig { authorityA = \"PLACEHOLDER\"; };"
            "}'"
        )
        boot_out = run_helper("hydra-fleet-bootstrap", ["bootstrap-fleet"], stdin_data=boot_in, pg_sec="hydra-postgres-bootstrap").strip()
        kube1.succeed(f"cat <<'EOF_BOOT' > /tmp/boot.json\n{boot_out}\nEOF_BOOT")
        roster_in = kube1.succeed(
            "HYDRA_BOOT=/tmp/boot.json HYDRA_SOURCES=/tmp/sources.json render-eks-fleet-manifest '"
            "let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            " s = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_SOURCES\"));"
            " c = f.fleetConfigs { receiptA = b.receipt_a; receiptB = b.receipt_b; sources = s; };"
            " in { a = c.\"reconcile-a.json\"; b = c.\"reconcile-b.json\"; }'"
        )
        run_helper("hydra-fleet-roster", ["install-rosters"], stdin_data=roster_in)
        kube1.succeed(f"{k} delete secret hydra-postgres-bootstrap")

    with subtest("Apply mkEvaluators, mkBuilders (cold 0 replicas), and mkControlPlane"):
        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_SOURCES=/tmp/sources.json render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" s = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_SOURCES\"));"
            f" in f.mkEvaluators {{ image = \"{FLEET_REF}\"; authorities = b.authorities; sources = s; zones = [\"az-a\" \"az-b\"]; }}"
            f"' | k3s kubectl apply -f -"
        )
        rollout("eval-a", 120)
        rollout("eval-b", 120)
        eval_a_node = kube1.succeed(f"{k} get pod -l app.kubernetes.io/name=eval-a -o jsonpath='{{.items[0].spec.nodeName}}'").strip()
        eval_b_node = kube1.succeed(f"{k} get pod -l app.kubernetes.io/name=eval-b -o jsonpath='{{.items[0].spec.nodeName}}'").strip()
        assert eval_a_node == "kube1" and eval_b_node == "kube2", (eval_a_node, eval_b_node)

        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_STAGING_PUB={shlex.quote(staging_pub)} render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" in f.mkBuilders {{"
            f" workerImage = \"{WORKER_REF}\";"
            f" receiptA = b.receipt_a;"
            f" cacheBucket = \"{GARAGE_BUCKET}\";"
            f" region = \"{GARAGE_REGION}\";"
            f" cacheEndpoint = \"http://infra:{GARAGE_PORT}\";"
            f" compression = \"none\";"
            f" cacheCredentialsSecret = \"hydra-cache-credentials\";"
            f" warmWorkers = [];"
            f" advertisedDerivationCaches = {{ builder = f.stagingUrl; }};"
            f" trustedPublicKeys = [ (builtins.getEnv \"HYDRA_STAGING_PUB\") ];"
            f"}}' | k3s kubectl apply -f -"
        )
        uid_a = kube1.succeed(f"{k} get deployment worker-a -o jsonpath='{{.metadata.uid}}'").strip()
        uid_b = kube1.succeed(f"{k} get deployment worker-b -o jsonpath='{{.metadata.uid}}'").strip()
        assert uid_a and uid_b, (uid_a, uid_b)
        assert kube1.succeed(f"{k} get deployment worker-a -o jsonpath='{{.spec.replicas}}'").strip() == "0"
        assert kube1.succeed(f"{k} get deployment worker-b -o jsonpath='{{.spec.replicas}}'").strip() == "0"

        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_SOURCES=/tmp/sources.json render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" s = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_SOURCES\"));"
            f" in f.mkControlPlane {{"
            f" image = \"{FLEET_REF}\";"
            f" receiptA = b.receipt_a; receiptB = b.receipt_b; sources = s;"
            f" deploymentUids = [\"{uid_a}\" \"{uid_b}\"];"
            f" warmWorkers = [];"
            f"}}' | k3s kubectl apply -f -"
        )
        for dep in ["scaler", "coordinator", "gateway"]:
            rollout(dep, 120)

    with subtest("Verify NetworkPolicy enforcement and gateway /api/v1/ready"):
        # Unlabeled pod must be blocked from gateway:8080 by NetworkPolicy.
        blocked = kube1.execute(
            f"{k} run netpol-denied --rm --attach --quiet --restart=Never --image={shlex.quote(FLEET_REF)} "
            f"--command -- /bin/curl -fsS --max-time 4 http://gateway.{NS}.svc.cluster.local:8080/api/v1/ready < /dev/null",
            timeout=timedelta(seconds=60),
        )[0]
        assert blocked != 0, "NetworkPolicy should block unlabeled pod from gateway:8080"

        # Start persistent submitter pod with hydra.io/submitter=true label.
        kube1.succeed(
            f"{k} run submitter --restart=Never --labels=hydra.io/submitter=true "
            f"--image={shlex.quote(FLEET_REF)} --command -- /bin/sleep 3600"
        )
        kube1.succeed(f"{k} wait --for=condition=Ready pod/submitter --timeout=120s")
        kube1.wait_until_succeeds(
            f"{k} exec submitter -- /bin/curl -fsS --max-time 5 http://gateway.{NS}.svc.cluster.local:8080/api/v1/ready",
            timeout=timedelta(seconds=60),
        )

    with subtest("Trigger concurrent demo/a + demo/b burst from 0 replicas across both workers"):
        tid_a = "k3s-burst-a"
        tid_b = "k3s-burst-b"
        trig_a = json.loads(kube1.succeed(
            f"{k} exec submitter -- /bin/curl -fsS --json '{{\"triggerId\":\"{tid_a}\",\"force\":false}}' "
            f"http://gateway.{NS}.svc.cluster.local:8080/api/v1/jobsets/demo/a/trigger"
        ))
        trig_b = json.loads(kube1.succeed(
            f"{k} exec submitter -- /bin/curl -fsS --json '{{\"triggerId\":\"{tid_b}\",\"force\":false}}' "
            f"http://gateway.{NS}.svc.cluster.local:8080/api/v1/jobsets/demo/b/trigger"
        ))
        run_a = trig_a["runId"]
        run_b = trig_b["runId"]

        # Wait for scaler (real RBAC) to wake BOTH worker-a (kube3) and worker-b (kube4) from 0 -> 1.
        try:
            kube1.wait_until_succeeds(
                f"test \"$({k} get deployment worker-a -o jsonpath='{{.spec.replicas}}')\" = 1 && "
                f"test \"$({k} get deployment worker-b -o jsonpath='{{.spec.replicas}}')\" = 1",
                timeout=timedelta(seconds=120),
            )
            kube1.wait_until_succeeds(
                f"test \"$({k} get pod -l hydra.io/worker=worker-a -o jsonpath='{{.items[0].spec.nodeName}}')\" = kube3 && "
                f"test \"$({k} get pod -l hydra.io/worker=worker-b -o jsonpath='{{.items[0].spec.nodeName}}')\" = kube4",
                timeout=timedelta(seconds=120),
            )
        except Exception:
            diag = kube1.execute(
                f"{k} get deploy,pods -o wide; "
                f"echo '=== SCALER ==='; {k} logs -l app.kubernetes.io/name=scaler --tail=50; "
                f"echo '=== COORD ==='; {k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=50; "
                f"echo '=== EVAL ==='; {k} logs -l app.kubernetes.io/name=eval-a --tail=30; {k} logs -l app.kubernetes.io/name=eval-b --tail=30"
            )[1]
            raise AssertionError(f"Workers failed to wake/schedule:\n{diag}")

        # Wait for both sandboxed builds (sleep 75 in parallel) + Garage S3 durable publication to succeed!
        def wait_succeeded(lane, run_id):
            def done(last):
                raw = kube1.succeed(
                    f"{k} exec submitter -- /bin/curl -fsS http://gateway.{NS}.svc.cluster.local:8080/api/v1/jobsets/demo/{lane}"
                )
                doc = json.loads(raw)
                latest = (doc.get("jobset") or {}).get("latest") or {}
                if latest.get("id") == run_id and latest.get("status") == "failed":
                    diag = kube1.execute(
                        f"{k} logs -l hydra.io/worker=worker-a --tail=60; "
                        f"{k} logs -l hydra.io/worker=worker-b --tail=60; "
                        f"{k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=40"
                    )[1]
                    raise AssertionError(f"demo/{lane} failed: {raw}\n{diag}")
                if last and (latest.get("id") != run_id or latest.get("status") != "succeeded"):
                    diag = kube1.execute(
                        f"{k} get pods -o wide; "
                        f"echo '=== WORKER-A ==='; {k} logs -l hydra.io/worker=worker-a --tail=60; "
                        f"echo '=== WORKER-B ==='; {k} logs -l hydra.io/worker=worker-b --tail=60; "
                        f"echo '=== COORD ==='; {k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=40"
                    )[1]
                    raise AssertionError(f"demo/{lane} timed out: {raw}\n{diag}")
                return latest.get("id") == run_id and latest.get("status") == "succeeded" and bool(latest.get("builds"))
            retry(done, timeout=timedelta(seconds=300))
            return json.loads(kube1.succeed(
                f"{k} exec submitter -- /bin/curl -fsS http://gateway.{NS}.svc.cluster.local:8080/api/v1/jobsets/demo/{lane}"
            ))

        res_a = wait_succeeded("a", run_a)
        res_b = wait_succeeded("b", run_b)
        out_a = res_a["jobset"]["latest"]["builds"][0]["reportedPath"]
        out_b = res_b["jobset"]["latest"]["builds"][0]["reportedPath"]
        assert out_a.startswith("/nix/store/") and out_b.startswith("/nix/store/"), (out_a, out_b)

        # Verify exact idempotent replay for both triggers.
        for lane, tid, rid in [("a", tid_a, run_a), ("b", tid_b, run_b)]:
            rep = json.loads(kube1.succeed(
                f"{k} exec submitter -- /bin/curl -fsS --json '{{\"triggerId\":\"{tid}\",\"force\":false}}' "
                f"http://gateway.{NS}.svc.cluster.local:8080/api/v1/jobsets/demo/{lane}/trigger"
            ))
            assert rep.get("runId") == rid and rep.get("replayed") is True, rep

    with subtest("Verify Garage S3 access controls and cold recover-cache with read-only receiver credentials"):
        narinfo_a = out_a[len("/nix/store/"):len("/nix/store/") + 32] + ".narinfo"
        infra.succeed(f"hydra-k3s-garage check-anonymous {shlex.quote(narinfo_a)}")
        infra.succeed("hydra-k3s-garage check-receiver-write")

        for lane, tid, expected_out in [("a", tid_a, out_a), ("b", tid_b, out_b)]:
            rec_profile = kube1.succeed(
                f"HYDRA_BOOT=/tmp/boot.json HYDRA_PUB={shlex.quote(cache_pub)} render-eks-fleet-manifest '"
                f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
                f" in f.recoveryConfig {{"
                f" receipt = b.receipt_{lane};"
                f" cacheBucket = \"{GARAGE_BUCKET}\";"
                f" region = \"{GARAGE_REGION}\";"
                f" cacheEndpoint = \"http://infra:{GARAGE_PORT}\";"
                f" compression = \"none\";"
                f" trustedPublicKey = builtins.getEnv \"HYDRA_PUB\";"
                f" directory = \"/tmp/recovery\";"
                f"}}'"
            )
            rec_out = run_helper(
                f"hydra-recover-{lane}",
                ["recover-cache", tid],
                stdin_data=rec_profile,
                sa="hydra-cache-reader",
                root=True,
                extra_vols=[{
                    "name": "s3-reader",
                    "secret": {
                        "secretName": "hydra-cache-reader-credentials",
                        "defaultMode": 256,
                        "items": [{"key": "credentials", "path": "credentials"}],
                    },
                }],
                extra_mounts=[{"name": "s3-reader", "mountPath": "/run/hydra/s3-reader", "readOnly": True}],
                extra_env=[
                    {"name": "AWS_SHARED_CREDENTIALS_FILE", "value": "/run/hydra/s3-reader/credentials"},
                    {"name": "AWS_CONFIG_FILE", "value": "/dev/null"},
                    {"name": "AWS_EC2_METADATA_DISABLED", "value": "true"},
                ],
            )
            assert expected_out in rec_out, (expected_out, rec_out)

    with subtest("Verify scaler scales both workers back down to 0 replicas after idle grace period"):
        kube1.wait_until_succeeds(
            f"test \"$({k} get deployment worker-a -o jsonpath='{{.spec.replicas}}')\" = 0 && "
            f"test \"$({k} get deployment worker-b -o jsonpath='{{.spec.replicas}}')\" = 0",
            timeout=timedelta(seconds=120),
        )
        # Confirm observer container in coordinator remained healthy (0 restarts).
        restarts = kube1.succeed(
            f"{k} get pods -l app.kubernetes.io/name=coordinator "
            f"-o jsonpath='{{range .items[*]}}{{range .status.containerStatuses[*]}}{{.name}}={{.restartCount}} {{end}}{{end}}'"
        )
        assert "observer=0" in restarts and "scheduler=0" in restarts and "reconciler-a=0" in restarts and "reconciler-b=0" in restarts, restarts

    with subtest("Verify killed eval-a -> eval-b automatic assignment-1 rescue, cold worker realization, and S3 recover-cache"):
        kube1.succeed("touch /var/lib/hydra-nix/slow-eval-a")
        tid_loss = "k3s-eval-loss-a"
        trig_loss = json.loads(kube1.succeed(
            f"{k} exec submitter -- /bin/curl -fsS --json '{{\"triggerId\":\"{tid_loss}\",\"force\":true}}' "
            f"http://gateway.{NS}.svc.cluster.local:8080/api/v1/jobsets/demo/a/trigger"
        ))
        run_loss = trig_loss["runId"]

        def wait_prefix(last):
            status, out = infra.execute(
                f"su - postgres -c \"psql -d ledger_a -tAc 'SELECT count(*) FROM hydra_resource_reserved.report_cursor WHERE request_id = {run_loss} AND frontier >= 1 AND total IS NULL;'\""
            )
            ok = status == 0 and out.strip().isdigit() and int(out.strip()) >= 1
            if last and not ok:
                diag = kube1.execute(
                    f"{k} logs -l app.kubernetes.io/name=eval-a --tail=40; "
                    f"{k} logs -l app.kubernetes.io/name=coordinator -c reconciler-a --tail=40"
                )[1]
                raise AssertionError(
                    f"report_cursor prefix not ingested for run_loss={run_loss}: status={status} out={out!r}\n{diag}"
                )
            return ok

        retry(wait_prefix, timeout=timedelta(seconds=60))

        kube1.succeed(f"{k} scale deployment/eval-a --replicas=0")
        kube1.execute(f"{k} delete pod -l app.kubernetes.io/name=eval-a --grace-period=0 --force || true")
        kube1.execute("pkill -9 -f 'hydra-evaluator-worker|iets' || true")
        kube1.wait_until_succeeds(
            f"test -z \"$({k} get pods -l app.kubernetes.io/name=eval-a -o name)\"",
            timeout=timedelta(seconds=120),
        )

        def wait_successor(last):
            status, out = infra.execute(
                "su - postgres -c \"psql -d ledger_a -tAc 'SELECT count(*) FROM hydra_resource_reserved.report_successors;'\""
            )
            ok = status == 0 and out.strip().isdigit() and int(out.strip()) >= 1
            if last and not ok:
                diag = kube1.execute(
                    f"{k} logs -l app.kubernetes.io/name=eval-b --tail=40; "
                    f"{k} logs -l app.kubernetes.io/name=coordinator -c reconciler-a --tail=40"
                )[1]
                raise AssertionError(
                    f"report_successors did not record rescue for run_loss={run_loss}: status={status} out={out!r}\n{diag}"
                )
            return ok

        retry(wait_successor, timeout=timedelta(seconds=60))

        def wait_rescued(lane, run_id):
            def done(last):
                raw = kube1.succeed(
                    f"{k} exec submitter -- /bin/curl -fsS http://gateway.{NS}.svc.cluster.local:8080/api/v1/jobsets/demo/{lane}"
                )
                doc = json.loads(raw)
                latest = (doc.get("jobset") or {}).get("latest") or {}
                builds = latest.get("builds") or []
                eval_info = latest.get("evaluation") or {}
                if latest.get("id") == run_id and (
                    latest.get("status") == "failed"
                    or (builds and builds[0].get("status") == "failed")
                ):
                    diag = kube1.execute(
                        f"{k} logs -l hydra.io/worker=worker-a --tail=60; "
                        f"{k} logs -l hydra.io/worker=worker-b --tail=60; "
                        f"{k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=40"
                    )[1]
                    raise AssertionError(f"demo/{lane} rescued run failed: {raw}\n{diag}")
                ready = (
                    latest.get("id") == run_id
                    and eval_info.get("status") == "pending"
                    and eval_info.get("message") != "Awaiting an evaluator grant"
                    and bool(builds)
                    and builds[0].get("status") == "succeeded"
                    and (builds[0].get("reportedPath") or "").startswith("/nix/store/")
                )
                if last and not ready:
                    diag = kube1.execute(
                        f"{k} get pods -o wide; "
                        f"echo '=== WORKER-A ==='; {k} logs -l hydra.io/worker=worker-a --tail=60; "
                        f"echo '=== WORKER-B ==='; {k} logs -l hydra.io/worker=worker-b --tail=60; "
                        f"echo '=== COORD ==='; {k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=40"
                    )[1]
                    raise AssertionError(f"demo/{lane} rescued run timed out: {raw}\n{diag}")
                return ready
            retry(done, timeout=timedelta(seconds=300))
            return json.loads(kube1.succeed(
                f"{k} exec submitter -- /bin/curl -fsS http://gateway.{NS}.svc.cluster.local:8080/api/v1/jobsets/demo/{lane}"
            ))

        res_loss = wait_rescued("a", run_loss)
        out_loss = res_loss["jobset"]["latest"]["builds"][0]["reportedPath"]
        assert out_loss.startswith("/nix/store/"), out_loss

        rec_profile_loss = kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_PUB={shlex.quote(cache_pub)} render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" in f.recoveryConfig {{"
            f" receipt = b.receipt_a;"
            f" cacheBucket = \"{GARAGE_BUCKET}\";"
            f" region = \"{GARAGE_REGION}\";"
            f" cacheEndpoint = \"http://infra:{GARAGE_PORT}\";"
            f" compression = \"none\";"
            f" trustedPublicKey = builtins.getEnv \"HYDRA_PUB\";"
            f" directory = \"/tmp/recovery\";"
            f"}}'"
        )
        rec_loss_out = run_helper(
            "hydra-recover-a-loss",
            ["recover-cache", tid_loss],
            stdin_data=rec_profile_loss,
            sa="hydra-cache-reader",
            root=True,
            extra_vols=[{
                "name": "s3-reader",
                "secret": {
                    "secretName": "hydra-cache-reader-credentials",
                    "defaultMode": 256,
                    "items": [{"key": "credentials", "path": "credentials"}],
                },
            }],
            extra_mounts=[{"name": "s3-reader", "mountPath": "/run/hydra/s3-reader", "readOnly": True}],
            extra_env=[
                {"name": "AWS_SHARED_CREDENTIALS_FILE", "value": "/run/hydra/s3-reader/credentials"},
                {"name": "AWS_CONFIG_FILE", "value": "/dev/null"},
                {"name": "AWS_EC2_METADATA_DISABLED", "value": "true"},
            ],
        )
        assert out_loss in rec_loss_out, (out_loss, rec_loss_out)

        kube1.succeed("rm -f /var/lib/hydra-nix/slow-eval-a")
        kube1.succeed(f"{k} scale deployment/eval-a --replicas=1")
        rollout("eval-a", 120)

        kube1.wait_until_succeeds(
            f"test \"$({k} get deployment worker-a -o jsonpath='{{.spec.replicas}}')\" = 0 && "
            f"test \"$({k} get deployment worker-b -o jsonpath='{{.spec.replicas}}')\" = 0",
            timeout=timedelta(seconds=120),
        )
        restarts_after = kube1.succeed(
            f"{k} get pods -l app.kubernetes.io/name=coordinator "
            f"-o jsonpath='{{range .items[*]}}{{range .status.containerStatuses[*]}}{{.name}}={{.restartCount}} {{end}}{{end}}'"
        )
        assert "observer=0" in restarts_after and "scheduler=0" in restarts_after and "reconciler-a=0" in restarts_after and "reconciler-b=0" in restarts_after, restarts_after
  '';
}
