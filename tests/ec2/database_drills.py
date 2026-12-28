import json
import re
import shlex
import time
from datetime import timedelta
from functools import partial

from patroni import live_writer as choose_writer, local_db


client = 'psql -XqAtw -v ON_ERROR_STOP=1 -d managed'
controller = f'PGPASSWORD=control-password {client} -U hydra_control'
builder = f'PGPASSWORD=worker-password {client} -U hydra_worker'
query = "SELECT host(inet_server_addr()), pg_is_in_recovery(), current_setting('synchronous_commit'), ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()"


def route(vm, command, expect):
    vm.wait_until_succeeds(f"{command} -c {shlex.quote(query)} | tee /dev/stderr | grep -Fx {shlex.quote(expect + '|f|remote_apply|t')}",
                           timeout=timedelta(seconds=120))


def provision_journal(control1, lane):
    # Use Hydra's own transaction, not the stronger session default used
    # for writer_probe. Do not retry writes or recreate a missing authority.
    control1.succeed(f"install -Dm600 /etc/journal-{lane}/services /run/hydra-fleet/pg.conf")
    authority = control1.succeed(f"hydra-evaluator-worker --provision-journal /etc/journal-{lane}/config").strip()
    assert re.fullmatch(r"hydra-journal-v1:[0-9a-f]{64}", authority), authority
    return authority


def verify_journal(control1, lane, expected):
    # Open the provisioned identity through the *new* writer route. Retry
    # only the listener inspection, never the journal provisioning command.
    config = f'/run/verify-{lane}.json'
    unit = f'verify-journal-{lane}'
    address = '127.0.0.1:20060'
    control1.succeed(
        f"jq --arg id {shlex.quote(expected)} '.prelaunchAuthority=$id' /etc/journal-{lane}/config >{config}",
        f'systemd-run --unit={unit} --setenv=LEAN_NUM_THREADS=2 '
        f'"$(command -v hydra-evaluator-worker)" --serve-postgres {config} {address}',
    )
    try:
        reply = control1.wait_until_succeeds(
            f'hydra-evaluator-worker --inspect-listener {config} {address}', timeout=timedelta(seconds=45))
        report = json.loads(reply)
        assert report['authority'] == expected and report['epoch'] == 0 and report['status'] == 'serving', report
    finally:
        control1.succeed(f'systemctl stop {unit}')


def run(*, subtest, start_all, control1, control2, worker, db_nodes, db_addresses):
    if not __debug__:
        raise RuntimeError("NixOS deployment checks require Python assertions")
    live_writer = partial(choose_writer, db_nodes=db_nodes, db_addresses=db_addresses)
    with subtest('Elect one strict synchronous writer behind independent TLS proxies'):
        start_all()
        for vm in (control1, control2, worker):
            vm.wait_for_unit('haproxy.service')
        original, candidate = live_writer(control2)
        major = original.succeed(local_db + " -c 'SHOW server_version_num'").strip()
        assert major.isdigit()
        for client_node in (*db_nodes.values(), control1, control2, worker):
            version = client_node.succeed('psql --version').strip()
            assert version.startswith(f'psql (PostgreSQL) {int(major) // 10000}.'), (client_node, version, major)
        print('Matched six psql clients to the Patroni server:', major, flush=True)
        candidate.fail('hydra-patroni-ready')
        original.succeed(f'''{local_db} -c "SELECT NOT rolcanlogin AND NOT rolsuper FROM pg_roles WHERE rolname='hydra_admin'" | grep -x t''')
        original.succeed(f'''{local_db} -c "ALTER ROLE hydra_admin LOGIN PASSWORD 'temporary-admin'"''')

    with subtest('Bootstrap seven databases with the packaged operator and revoke bootstrap access'):
        # This guest also models the DBA's connection through control1's local
        # proxy. The bootstrap action never opens SSH. Use disposable test keys.
        control1.succeed('''set -eu
        umask 077
        mkdir -p /root/operator/inputs
        cd /root/operator
        ssh-keygen -qt ed25519 -N '' -f identity
        for host in control1 control2 worker; do
            ssh-keygen -qt ed25519 -N '' -f "$host"
            echo "$host $(cut -d' ' -f1,2 "$host.pub")" >>known_hosts
        done
        cp "$PGSSLROOTCERT" inputs/ca.pem
        chmod 600 inputs/ca.pem
        printf %s temporary-admin >admin-password
        for role in control worker eval-a eval-b; do printf %s "$role-password" >"inputs/password-$role"; done
    ''')
        bootstrap = 'hydra-static-operator /root/operator bootstrap'
        # The REST leader may be elected before this client's HAProxy has
        # finished its own checks. Retry only the read, never database creation.
        route(control1, 'PGPASSWORD=temporary-admin psql -XqAtw -U hydra_admin -d postgres', db_addresses[original.name])
        control1.succeed(bootstrap)
        assert 'database or role already present' in control1.fail(bootstrap + ' 2>&1')
        original.succeed(f'''{local_db} -c "ALTER ROLE hydra_admin NOLOGIN PASSWORD NULL"''')
        denied = control1.fail('PGPASSWORD=temporary-admin psql -Xw -U hydra_admin -d postgres -c "SELECT 1" 2>&1')
        assert 'password authentication failed' in denied, denied
        route(control2, controller, db_addresses[original.name])
        route(worker, builder, db_addresses[original.name])
        assert "no pg_hba.conf entry" in worker.fail(controller + " -c 'SELECT 1' 2>&1")
        assert "no pg_hba.conf entry" in worker.fail('PGSSLMODE=disable ' + builder + " -c 'SELECT 1' 2>&1")
        control2.succeed(controller + " -c 'CREATE TABLE writer_probe (id integer PRIMARY KEY); GRANT SELECT ON writer_probe TO hydra_worker; INSERT INTO writer_probe VALUES (1)'")
        assert worker.succeed(builder + " -c 'TABLE writer_probe'").strip() == '1'

    with subtest('A named standby with paused replay is not ready even before a promotion'):
        # Keep Patroni running with the original strict synchronous settings.
        # Sample, pause, and resume on the same standby; no writer switch here.
        assert live_writer(control2) == (original, candidate)
        check = f'hydra-patroni-ready --standby {candidate.name}'
        hook = '/etc/test-replay-check'
        other = next(vm for vm in db_nodes.values() if vm not in (original, candidate))
        original.fail('hydra-patroni-ready --standby ' + original.name)
        assert 'Expected no arguments' in candidate.fail('hydra-patroni-ready --standby ' + other.name + ' 2>&1')
        # The third member may have caught up, but it is not the named candidate.
        other.wait_until_succeeds(hook, timeout=timedelta(seconds=45))
        other.fail('hydra-patroni-ready --standby ' + other.name)
        candidate.succeed(check, hook)
        candidate.succeed(local_db + " -c 'SELECT pg_wal_replay_pause()'")
        try:
            candidate.wait_until_succeeds(local_db + " -c 'SELECT pg_is_wal_replay_paused()' | grep -x t",
                                          timeout=timedelta(seconds=15))
            primary_status = original.execute('hydra-patroni-ready')
            refusal = candidate.fail(check + ' 2>&1')
            assert 'f|t|t|' in refusal, refusal
            candidate.fail(hook)
            print('Paused standby: primary sample', primary_status, 'local refusal', refusal, flush=True)
            # A real acknowledged WAL flush need not yet be a visible row.
            # REST and SQL readiness do not imply this proxy is UP (a single
            # missed check marks it DOWN). Retry a read only, never the INSERT.
            route(control2, controller, db_addresses[original.name])
            point = control2.succeed(
                controller + ' -c "BEGIN; SET LOCAL synchronous_commit=on; INSERT INTO writer_probe VALUES (3); COMMIT"'
                + ' -c "SELECT pg_current_wal_flush_lsn()"', timeout=timedelta(seconds=15)).strip()
            assert re.fullmatch('[0-9A-F]+/[0-9A-F]+', point), point
            read_local = local_db.replace('-d postgres', '-d managed')
            count = read_local + " -c 'SELECT count(*) FROM writer_probe WHERE id=3'"
            synced = ("SELECT sync_state='sync' AND state='streaming' AND "
                      f"flush_lsn >= '{point}' AND replay_lsn < '{point}' "
                      f"FROM pg_stat_replication WHERE application_name='{candidate.name}'")
            received = (f"SELECT pg_last_wal_receive_lsn()>='{point}' AND pg_last_wal_replay_lsn()<'{point}' "
                        "AND pg_is_wal_replay_paused()")
            for machine, sql in ((original, synced), (candidate, received)):
                machine.wait_until_succeeds(f'{local_db} -c {shlex.quote(sql)} | grep -x t', timeout=timedelta(seconds=15))
            assert candidate.succeed(count).strip() == '0'
            refused = candidate.fail(check + ' 2>&1')
            assert 'f|t|t|' in refused, refused
            candidate.fail(hook)
            print('After acknowledged flush with replay paused:', point, refused, flush=True)
        finally:
            candidate.succeed(local_db + " -c 'SELECT pg_wal_replay_resume()'")
        candidate.wait_until_succeeds(check, timeout=timedelta(seconds=45))
        assert candidate.succeed(count).strip() == '1'
        candidate.succeed(hook)
        assert live_writer(control2) == (original, candidate)
        route(control2, controller, db_addresses[original.name])
        control2.succeed(controller + " -c 'DELETE FROM writer_probe WHERE id=3'")
        assert candidate.succeed(count).strip() == '0'

    with subtest('Crash the writer, preserve the commit and accept a new write through the same proxies'):
        authority_a = provision_journal(control1, 'a')
        proc = original.process
        assert proc is not None and proc.poll() is None
        original.crash()
        assert proc.poll() is not None
        promoted, synchronous = live_writer(control2, original.name)
        assert promoted == candidate and synchronous != original
        route(control1, controller, db_addresses[promoted.name])
        verify_journal(control1, 'a', authority_a)
        authority_b = provision_journal(control1, 'b')
        assert authority_b != authority_a
        verify_journal(control1, 'b', authority_b)
        route(control2, controller, db_addresses[promoted.name])
        route(worker, builder, db_addresses[promoted.name])
        assert worker.succeed(builder + " -c 'TABLE writer_probe'").strip() == '1'
        # This later commit must reach the rejoining replica, after both journal writes.
        control2.succeed(controller + " -c 'INSERT INTO writer_probe VALUES (2)'")
        assert worker.succeed(builder + " -c 'SELECT id FROM writer_probe ORDER BY id'").split() == ['1', '2']

    with subtest('Former writer rejoins in recovery and replays the later commit'):
        original.start()
        original.wait_for_unit('patroni.service')
        replica = "SELECT pg_is_in_recovery() AND current_setting('transaction_read_only')='on' AND EXISTS (SELECT FROM writer_probe WHERE id=2)"
        read_local = local_db.replace('-d postgres', '-d managed')
        original.wait_until_succeeds(f"{read_local} -c {shlex.quote(replica)} | grep -x t", timeout=timedelta(seconds=150))
        assert 'read-only' in original.fail(read_local + " -c 'INSERT INTO writer_probe VALUES (3)' 2>&1")
        assert live_writer(control2)[0] == promoted
        route(worker, builder, db_addresses[promoted.name])


    with subtest('A vanished controller cannot strand the next writer client behind its transaction'):
        # Compare two PostgreSQL sessions through the *same* HAProxy on a
        # controller about to disappear. The only difference in the two role
        # service files is the server-side TCP options. No Hydra locks or rows.
        # Exclude the harness's default 15s statement timeout on both sides.
        control1.succeed('test "$(sed \'/^options=/d\' /etc/bounded)" = "$(cat /etc/original)"')
        # Each proxy converges independently. One missed health check marked
        # the writer DOWN on control2 even after a successful worker probe.
        for host in (control1, control2):
            route(host, controller, db_addresses[promoted.name])
        profiles = {1: 'bounded', 2: 'original'}
        # PostgreSQL reports these in seconds, seconds, probes and ms.
        settings = """SELECT ssl, current_setting('statement_timeout'), current_setting('tcp_keepalives_idle'),
                  current_setting('tcp_keepalives_interval'), current_setting('tcp_keepalives_count'),
                  current_setting('tcp_user_timeout') FROM pg_stat_ssl WHERE pid=pg_backend_pid()"""
        for row, profile in profiles.items():
            env = f'PGSERVICEFILE=/etc/{profile}'
            observed = control1.succeed(f'env -u PGOPTIONS {env} psql -XqAtw -d service=managed -c {shlex.quote(settings)}').strip()
            print('Server connection settings through local proxy:', profile, observed, flush=True)
            if row == 1:
                assert observed == 't|0|5|2|3|10000', observed
            else:
                assert observed.startswith('t|0|') and observed != 't|0|5|2|3|10000', observed
            hold = f"""BEGIN;
          SET LOCAL application_name='stranded-{profile}';
          SELECT id FROM writer_probe WHERE id={row} FOR UPDATE;
          \\! sleep 120
          ROLLBACK;"""
            control1.succeed(f'printf %s {shlex.quote(hold)} >/run/hold-{profile}.sql',
                             f'systemd-run --unit=hold-{profile} --setenv={env} --setenv=PATH=/run/current-system/sw/bin:/bin '
                             '$(command -v psql) '
                             f'-Xqw -v ON_ERROR_STOP=1 -d service=managed -f /run/hold-{profile}.sql')

        holders = local_db + ' -c ' + shlex.quote("""SELECT application_name FROM pg_stat_activity
      WHERE application_name IN ('stranded-bounded','stranded-original') AND usename='hydra_control'
        AND datname='managed' AND state='idle in transaction' ORDER BY 1""")
        promoted.wait_until_succeeds(f'{holders} | grep -c ^stranded- | grep -x 2', timeout=timedelta(seconds=10))
        free_rows = controller + " -c 'SELECT id FROM writer_probe ORDER BY id FOR UPDATE SKIP LOCKED'"
        assert control2.succeed(free_rows).strip() == ''
        # Start both conflicting reads now. A failed connection or an absent
        # proxy must not be counted as a wait, even for the negative control.
        for row, profile in profiles.items():
            sql = f'SELECT id FROM writer_probe WHERE id={row} FOR UPDATE'
            # Use the same independent proxy and login for both waiters. The
            # transient services do not inherit the shell's PGOPTIONS.
            waiter = (f'{controller} -c {shlex.quote(sql)} >/run/{profile}.out 2>&1; '
                      f'echo $? >/run/{profile}.exit')
            control2.succeed(f'systemd-run --unit=wait-{profile} --setenv=PGAPPNAME=wait-{profile} '
                             '--setenv=PGHOST="$PGHOST" --setenv=PGSSLMODE=verify-full --setenv=PGSSLROOTCERT="$PGSSLROOTCERT" '
                             '--setenv=PATH=/run/current-system/sw/bin:/bin '
                             f'/bin/sh -c {shlex.quote(waiter)}')
        pairs = local_db + ' -c ' + shlex.quote("""SELECT count(DISTINCT w.pid) FROM pg_stat_activity w
      JOIN pg_stat_activity h ON h.pid = ANY(pg_blocking_pids(w.pid))
      WHERE h.application_name IN ('stranded-bounded','stranded-original') AND h.state='idle in transaction'
        AND w.application_name=replace(h.application_name,'stranded-', 'wait-') AND w.wait_event_type='Lock'
        AND w.datname='managed' AND w.usename='hydra_control'""")
        promoted.wait_until_succeeds(f'{pairs} | grep -x 2', timeout=timedelta(seconds=10))
        victim = control1.process
        assert victim is not None and victim.poll() is None
        start = time.monotonic()
        control1.crash()
        assert victim.poll() is not None
        # One pair should make progress before the existing HAProxy deadline,
        # leaving the other pair visible to the independent DBA connection.
        control2.wait_until_succeeds('test -s /run/bounded.exit', timeout=timedelta(seconds=26))
        control2.succeed('grep -x 0 /run/bounded.exit', 'grep -x 1 /run/bounded.out', 'test ! -e /run/original.exit')
        acquired = time.monotonic() - start
        assert promoted.succeed(pairs).strip() == '1'
        control2.wait_until_succeeds('test -s /run/original.exit', timeout=timedelta(seconds=40))
        elapsed = time.monotonic() - start
        control2.succeed('grep -x 2 /run/original.exit')
        error = control2.succeed('cat /run/original.out')
        assert 'connection to server was lost' in error or 'server closed the connection' in error, error
        assert elapsed >= 25, (elapsed, error)
        assert promoted.succeed(holders).strip() == 'stranded-original'
        assert control2.succeed(free_rows).strip() == '1'
        assert worker.succeed(builder + " -c 'SELECT id FROM writer_probe ORDER BY id'").split() == ['1', '2']
        print(f'Bounded lock acquired after {acquired:.2f}s; original waiter disconnected after {elapsed:.2f}s; '
              'original holder still idle', flush=True)
