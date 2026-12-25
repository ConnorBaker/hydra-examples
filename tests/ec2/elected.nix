# Use two controller connections to an isolated, fresh PostgreSQL database.
# The input is a projection of the separate load test, not a mutable Hydra DB.
{ pkgs, workload }:
let
  inherit (pkgs) lib;
  pools = (lib.importJSON ../../examples/eks-fleet/load.tfvars.json).builder_pools;
  roster = import ../../examples/eks-fleet/pools.nix { inherit lib pools; };
  python = pkgs.python3.withPackages (p: [
    p.botocore
    p.psycopg2
  ]);
in
pkgs.runCommand "hydra-ec2-offline-actuator"
  {
    nativeBuildInputs = [ pkgs.postgresql ];
    LIFECYCLE = builtins.toJSON { inherit pools roster; };
    WORKLOAD = workload;
  }
  ''
    export PGHOST="$TMPDIR" PGDATA="$TMPDIR/data" PGUSER=lab
    initdb --no-locale --encoding=UTF8 --username=lab --auth-host=reject --auth-local=trust
    trap 'pg_ctl -w -m immediate stop' EXIT
    pg_ctl -w -l "$TMPDIR/local.log" -o "-k '$PGHOST' -c listen_addresses=" start
    createdb experiment
    export PYTHONPATH=${../../modules/ec2} AWS_EC2_METADATA_DISABLED=true
    timeout 50 ${python}/bin/python3 -B ${./.}/test_elected.py -v
    touch "$out"
  ''
