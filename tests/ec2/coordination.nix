# Exercise the capacity journal under real independent PostgreSQL sessions.
{ pkgs }:
let
  python = pkgs.python3.withPackages (p: [ p.psycopg2 ]);
in
pkgs.runCommand "hydra-capacity-election" { nativeBuildInputs = [ pkgs.postgresql ]; } ''
  export PGHOST="$TMPDIR" PGDATA="$TMPDIR/data" PGUSER=lab
  initdb --no-locale --encoding=UTF8 --username=lab --auth-host=reject --auth-local=trust
  trap 'pg_ctl -w -m immediate stop' EXIT
  pg_ctl -w -l "$TMPDIR/local.log" -o "-k '$PGHOST' -c listen_addresses=" start
  createdb managed
  export PYTHONPATH=${../../modules/ec2}
  timeout 45 ${python}/bin/python3 -B ${./coordination_db.py}
  touch "$out"
''
