# Serialize only elected gate operations with capacity overrides. A dead
# controller cannot leave timers disabled on other machines. A busy timer
# skips this tick instead of superseding another round during an offline probe.
{ pkgs, lib, ... }:
let
  python = pkgs.python3.withPackages (p: [ p.psycopg2 ]);
  pass = pkgs.writeText "hydra-gate-pass.py" ''
    import os, subprocess, psycopg2
    os.environ['PGSERVICEFILE'] = '/run/hydra-fleet/pg.conf'
    db = psycopg2.connect(service='managed', connect_timeout=10)
    db.autocommit = True
    try:
        with db.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_lock(71564373)')
            if not cursor.fetchone()[0]:
                raise SystemExit(0)
            # Registration at first boot uses --no-advertise. Only that
            # bootstrap window needs the timer's write path. Once tracked,
            # no timer (even a disconnected one) should contest an election:
            # the elected register command publishes its own directory row.
            cursor.execute('SELECT EXISTS (SELECT FROM fleet_capacity.current)')
            tracked = cursor.fetchone()[0]
            command = 'inspect-managed-host-group' if tracked else 'reconcile-managed-host-group'
            subprocess.run(['/run/current-system/sw/bin/hydra-scheduler-postgres',
                            command, '/run/hydra-fleet/host-group.json',
                            *([] if tracked else ['--once'])], check=True)
    finally:
        db.close()
  '';
in
{
  systemd.services.hydra-host-group.serviceConfig.ExecStart =
    lib.mkForce "${python}/bin/python3 -I ${pass}";
  environment.etc."hydra-fleet/gate-interlock".text = "71564373:inspect-v1\n";
}
