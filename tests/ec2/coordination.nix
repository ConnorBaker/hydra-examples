# Exercise the capacity journal under real independent PostgreSQL sessions.
{ pkgs, bootstrap }:
let
  python = pkgs.python3.withPackages (p: [ p.psycopg2 ]);
in
pkgs.runCommand "hydra-capacity-election" { nativeBuildInputs = [ pkgs.postgresql ]; } ''
  export PGHOST="$TMPDIR" PGDATA="$TMPDIR/data" PGUSER=lab
  initdb --no-locale --encoding=UTF8 --username=lab --auth-host=reject --auth-local=trust
  trap 'pg_ctl -w -m immediate stop' EXIT
  pg_ctl -w -l "$TMPDIR/local.log" -o "-k '$PGHOST' -c listen_addresses=" start
  psql -Xq -v ON_ERROR_STOP=1 postgres -c 'CREATE ROLE hydra_admin LOGIN CREATEDB CREATEROLE'
  export HYDRA_{CONTROL,WORKER,EVAL_A,EVAL_B}_PASSWORD=fixture
  psql -XqAtw -U hydra_admin -d postgres -f ${bootstrap} | grep -Fx initialized
  export PYTHONPATH=${../../modules/ec2}
  timeout 45 ${python}/bin/python3 -B ${./coordination_db.py}
  touch "$out"
''
