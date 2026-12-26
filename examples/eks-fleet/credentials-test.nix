{ pkgs, deployEksFleet }:
pkgs.runCommand "hydra-eks-fleet-credentials"
  {
    nativeBuildInputs = with pkgs; [
      postgresql
      openssl
      kubectl
      jq
      nix
      python3
    ];
  }
  ''
    set -euo pipefail
    umask 077
    export HOME="$PWD" KUBECONFIG=/dev/null PGDATA="$PWD/data" PGHOST=127.0.0.1 PGPORT=5432
    export PGSSLMODE=verify-full PGSSLROOTCERT="$PWD/ca.pem" PGPASSFILE="$PWD/pgpass"
    STATE_DIR=$PWD tmp=$PWD WRITER=$PGHOST TMP_SECRET=bootstrap IMAGE=test
    KCTL=(kubectl)
    source ${./db-credentials.sh}
    nix_eval() {
      # Keep runtime values outside the Nix store. Override only the CA mount location.
      nix --extra-experimental-features nix-command eval --store dummy:// --json --impure \
        --expr "let renderer = import ${import ../../nix/eks-renderer.nix { inherit (pkgs) lib; }};
          lib = import ${pkgs.path}/lib;
          cfg = renderer { inherit lib; };
          sharedCfg = renderer { inherit lib; sharedEvaluation = true; };
          f.roleServiceConf = args: cfg.roleServiceConf (args // { caPath = builtins.getEnv \"PGSSLROOTCERT\"; }); in $1"
    }

    initdb --no-locale --encoding=UTF8 --auth-local=trust --auth-host=scram-sha-256 --username=postgres
    openssl req -x509 -newkey rsa:2048 -nodes -keyout "$PGDATA/server.key" -out ca.pem \
      -subj /CN=localhost -addext 'subjectAltName=IP:127.0.0.1' -days 1 2>/dev/null
    cp ca.pem "$PGDATA/server.crt"
    pg_ctl -w -l "$PWD/postgres.log" -o "-h 127.0.0.1 -k $PWD -c ssl=on" start
    trap 'pg_ctl -w -m immediate stop' EXIT
    psql -X -h "$PWD" -U postgres -v ON_ERROR_STOP=1 -c "CREATE ROLE hydra_admin LOGIN CREATEDB CREATEROLE PASSWORD 'fixture'"
    printf '127.0.0.1:5432:*:hydra_admin:fixture\n' > pgpass

    # Feed the exact Secret bytes to the environment references in the real Pod spec.
    bootstrap() {
      DB_MODE=$1
      bootstrap_secret > secret.json
      bootstrap_overrides ${./bootstrap-login.sh} > pod.json
      python3 - "$1" <<'PY'
    import base64, json, os, subprocess, sys, tempfile
    from pathlib import Path

    data = json.load(open('secret.json'))['data']
    spec = json.load(open('pod.json'))['spec']
    pod = spec['containers'][0]
    env = dict(os.environ)
    with tempfile.TemporaryDirectory(dir=os.getcwd()) as root:
        # Mount Pod volumes below the sandbox working directory. Execute the real
        # container command and feed SQL on stdin, as kubectl run -i does.
        def localize(text):
            return text.replace('/run/pg-secret/', 'mount/').replace('/tmp/', 'scratch/')
        for name in ['mount', 'scratch']:
            Path(root, name).mkdir()
        assert spec['volumes'][0]['secret']['secretName'] == 'bootstrap'
        for key, value in data.items():
            Path(root, 'mount', key).write_bytes(base64.b64decode(value))
        for e in pod['env']:
            if 'valueFrom' in e:
                ref = e['valueFrom']['secretKeyRef']
                assert ref['name'] == 'bootstrap'
                env[e['name']] = base64.b64decode(data[ref['key']]).decode()
            else:
                env[e['name']] = localize(e['value'])
        command = [localize(arg) for arg in pod['command']]
        if sys.argv[1] == 'legacy':
            env['PGPASSFILE'] = 'mount/pgpass'
            command = ['psql','-Xqw','-v','ON_ERROR_STOP=1','-U','hydra_admin','-d','postgres']
        with open('${../../modules/hydra/bootstrap-rds.sql}') as sql:
            subprocess.run(command, env=env, cwd=root, stdin=sql, check=True)
    PY
    }
    # The shared renderer enables server TCP probes only behind a local
    # Patroni proxy. Inspect the session, not a particular file spelling or
    # the server's own defaults. The second column counts client overrides.
    session_settings() {
      PGSERVICEFILE="$PWD/pg-$1.conf" psql -Xqw "service=$2" -Atc "
        SELECT (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()),
               count(*) FILTER (WHERE source = 'client')
          FROM pg_settings
         WHERE name IN ('tcp_keepalives_idle', 'tcp_keepalives_interval',
                        'tcp_keepalives_count', 'tcp_user_timeout')
        HAVING count(*) = 4"
    }
    check_access() {
      render_db_services
      for pair in control:source_a control:ledger_a control:source_b control:ledger_b control:managed worker:managed eval-a:journal_a eval-b:journal_b; do
        session_settings "''${pair%:*}" "''${pair#*:}" | grep -qxF 't|0'
      done
      PGOPTIONS='-c tcp_keepalives_idle=5' session_settings control managed | grep -qxF 't|1'
      for pair in control:managed:journal_a worker:managed:source_a eval-a:journal_a:journal_b eval-b:journal_b:managed; do
        IFS=: read -r role service denied <<< "$pair"
        if PGSERVICEFILE="$PWD/pg-$role.conf" psql -Xqw "service=$service dbname=$denied" -c 'SELECT 1' 2>denial; then exit 1; fi
        grep -q 'permission denied for database' denial
      done
    }

    if prepare_db_passwords install; then exit 1; fi
    prepare_db_passwords bootstrap
    sha256sum db-password-* > expected
    mv db-password-worker missing
    if prepare_db_passwords bootstrap; then exit 1; fi
    mv missing db-password-worker
    bootstrap bootstrap
    prepare_db_passwords install
    check_access
    prepare_db_passwords bootstrap
    bootstrap bootstrap
    sha256sum -c expected
    check_access
    # kubectl itself renders the Secret. Stub only the cluster lookup.
    get_or_render() {
      if [[ $1 == get ]]; then cat runtime.json; else kubectl "$@"; fi
    }
    KCTL=(get_or_render)
    pending_secrets=()
    : > runtime.json
    stage_secret control --from-file=pg_service.conf=pg-control.conf --from-file=ca.pem
    cp "''${pending_secrets[0]}" runtime.json
    stage_secret control --from-file=pg_service.conf=pg-control.conf --from-file=ca.pem
    [[ ''${#pending_secrets[@]} == 1 ]]
    echo 'wrong' >> pg-control.conf
    if stage_secret control --from-file=pg_service.conf=pg-control.conf --from-file=ca.pem; then exit 1; fi
    KCTL=(kubectl)
    render_db_services

    # Recreate the pre-fix role values with the original SQL, not by editing the catalog.
    pg_ctl -w -m fast stop
    mv "$PGDATA" initial
    initdb --no-locale --encoding=UTF8 --auth-local=trust --auth-host=scram-sha-256 --username=postgres
    cp initial/server.{crt,key} "$PGDATA/"
    pg_ctl -w -l "$PWD/postgres.log" -o "-h 127.0.0.1 -k $PWD -c ssl=on" start
    psql -X -h "$PWD" -U postgres -v ON_ERROR_STOP=1 -c "CREATE ROLE hydra_admin LOGIN CREATEDB CREATEROLE PASSWORD 'fixture'"
    for file in db-password-*; do printf '\n' >> "$file"; done
    if prepare_db_passwords bootstrap; then exit 1; fi
    if prepare_db_passwords install; then exit 1; fi
    bootstrap legacy
    if PGSERVICEFILE="$PWD/pg-control.conf" psql -Xqw 'service=managed' -c 'SELECT 1' 2>legacy; then exit 1; fi
    grep -q 'password authentication failed' legacy
    prepare_db_passwords repair
    bootstrap repair
    bootstrap repair  # retry after Pod exit but before operator files were committed
    finish_db_repair
    sha256sum -c expected
    prepare_db_passwords install
    check_access
    python3 -I ${./control-install-test.py} ${./control-install.py} ${./control-capacity.json}
    bash ${./roster-test.sh} ${./installation.sh} ${./helper.sh}
    export -f nix_eval
    bash ${./operator-test.sh} ${pkgs.lib.getExe deployEksFleet} ${./installation.sh}
    touch "$out"
  ''
