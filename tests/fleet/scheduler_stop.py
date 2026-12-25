"""H5: compare signal recipients with a shared pass waiting on a real table lock.

Run only in the isolated PostgreSQL fixture, before starting any other client.
A process group models signal delivery, not systemd's deadline or cgroup cleanup.
"""
import json
import os
from contextlib import contextmanager
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time


psql, binary, profile, reconciler, roster, services = sys.argv[1:7]
assert sys.argv[7:] in ([], ['charged'])
charged = bool(sys.argv[7:])
config = Path(profile).with_name('stop-probe.json')
config.write_text(json.dumps(json.loads(Path(profile).read_text()) | {'interval': 60000}))
command = [binary, 'schedule-managed-warm-shared-group', str(config)]
client = [psql, '-XqAtw', '-v', 'ON_ERROR_STOP=1']


def sql(query):
    return subprocess.check_output(client + ['-d', 'postgres', '-c', query], text=True, timeout=5).strip()


def wait_for(predicate, proc):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise RuntimeError(f'poller exited early: {proc.communicate()}')
        if predicate():
            return
        time.sleep(0.05)
    raise TimeoutError('poller never reached signal boundary')


def sessions():
    # Local administrative clients use Unix sockets. All application clients
    # use verified TLS here. Never log queries, connection strings or secrets.
    data = sql("""SELECT json_build_object(
        'pid', a.pid, 'db', a.datname, 'socket', a.client_port = -1, 'tls', s.ssl,
        'state', a.state, 'wait', a.wait_event_type, 'event', a.wait_event,
        'transaction', a.xact_start IS NOT NULL, 'blockers', pg_blocking_pids(a.pid),
        'age_ms', trunc(1000 * extract(epoch FROM clock_timestamp() - a.backend_start)))
        FROM pg_stat_activity a LEFT JOIN pg_stat_ssl s USING(pid)
        WHERE a.backend_type='client backend' AND a.datname <> 'postgres' ORDER BY a.pid""")
    return [json.loads(line) for line in data.splitlines()]


def observe_disconnect(initial):
    # The elapsed time is between observations, not a timestamp of socket close.
    start = time.monotonic()
    current = initial
    while current and time.monotonic() - start < 2:
        time.sleep(0.02)
        current = sessions()
    return {'initial': initial, 'last': current, 'elapsed_s': round(time.monotonic() - start, 3)}


def require_stopped():
    remaining = sessions()
    if remaining:
        # Never turn a failure of the first observation into a pass on retry.
        raise AssertionError(f'database session still open: {observe_disconnect(remaining)}')


def blocked_backend(holder):
    rows = sessions()
    blocked = [row for row in rows if holder in row['blockers']]
    if not blocked:
        return None
    assert len(blocked) == 1, rows
    row, = blocked
    assert row['transaction'] and row['state'] == 'active' and row['tls'] and row['wait'] == 'Lock', rows
    assert any(r['pid'] == holder and r['socket'] and r['transaction'] for r in rows), rows
    return row['pid']


def idle():
    # The process may reuse a libpq session between passes. An open
    # transaction is not idle. After exit require full disconnect instead.
    return sql("SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' "
               "AND datname <> 'postgres' AND (state IS DISTINCT FROM 'idle' OR xact_start IS NOT NULL)") == '0'


def last_lane_visits():
    return int(sql("SELECT sessions FROM pg_stat_database WHERE datname='ledger_b'"))


@contextmanager
def table_lock(database, table):
    with subprocess.Popen(client + ['-d', database], text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as lock:
        lock.stdin.write(f'BEGIN; LOCK hydra_resource_reserved.{table} IN ACCESS EXCLUSIVE MODE; '
                         'SELECT pg_backend_pid();\n')
        lock.stdin.flush()
        holder = int(lock.stdout.readline())

        def release():
            lock.communicate('ROLLBACK;\n', timeout=5)
            assert lock.returncode == 0

        try:
            yield holder, release
        finally:
            if lock.poll() is None:
                release()


def disconnect_control():
    # No Hydra poller. Terminating psql need not remove a *server* backend
    # that cannot yet finish its statement. Identify both PIDs before TERM.
    require_stopped()
    with table_lock('managed', 'pool') as (holder, release), subprocess.Popen(
            client + ['-d', 'service=managed', '-c', 'SELECT 1 FROM hydra_resource_reserved.pool LIMIT 1'],
            env=os.environ | {'PGSERVICEFILE': services}) as proc:
        try:
            wait_for(lambda: blocked_backend(holder), proc)
            waiter = blocked_backend(holder)
            assert waiter and waiter != holder
            proc.terminate()
            assert proc.wait(timeout=5) == -signal.SIGTERM
            held = sessions()
            assert {r['pid'] for r in held} in ({holder}, {holder, waiter}), held
            release()
        finally:
            if proc.poll() is None:
                proc.kill()
        result = observe_disconnect(sessions())
        print(f'H5 psql-only: {holder=}, {waiter=}, after client exit before unlock: {held}, '
              f'after unlock: {result}', flush=True)
        assert not result['last']


def signal_boundary(label, proc, scope, holder, waiter):
    # Locate the original blocked server PID while the fixture still holds
    # the lock. The main poller, its client and its backend are independent.
    time.sleep(0.4)
    status = proc.poll()
    observed = blocked_backend(holder)
    assert observed in (None, waiter), (holder, waiter, observed)
    print(f'H5 before unlock: {label} {scope=} {status=} {holder=} {waiter=} '
          f'same blocked TLS backend={observed == waiter}', flush=True)
    if scope == 'main':
        assert status is None and observed == waiter, f'{label} lost its blocked child'


def probe(scope, blocked):
    require_stopped()
    visits = last_lane_visits()
    with table_lock('managed', 'pool') as (holder, release):
        proc = subprocess.Popen(command, start_new_session=True, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=os.environ | {'LEAN_NUM_THREADS': '2'})
        try:
            wait_for(lambda: blocked_backend(holder), proc)
            waiter = blocked_backend(holder)
            assert waiter
            if not blocked:
                release()
                # Require the pass to have continued through the second lane,
                # then a quiet window well inside the long poll interval.
                wait_for(lambda: last_lane_visits() > visits and idle(), proc)
                time.sleep(1)
                assert idle() and proc.poll() is None
            started = time.monotonic()
            if scope == 'main':
                proc.terminate()
            else:
                os.killpg(proc.pid, signal.SIGTERM)
            if blocked:
                signal_boundary('scheduler', proc, scope, holder, waiter)
                release()
            stdout, stderr = proc.communicate(timeout=12)
            elapsed = time.monotonic() - started
            check_exit('scheduler', scope, blocked, holder, waiter)
            assert proc.returncode == 0 and not stdout, (proc.returncode, stdout, stderr)
            if not blocked or scope == 'main':
                assert not stderr and last_lane_visits() > visits, stderr
            else:
                # A cancelled child is evidence of a different stop policy,
                # not a successful pass. Do not require a particular failure.
                assert not stderr or 'psql exited with status 143' in stderr, stderr
            print(f'H5: {scope=}, {blocked=}, TERM to exit observed in {elapsed:.3f}s, '
                  f'pass diagnostic: {stderr.strip() or "none"}', flush=True)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def check_exit(label, scope, blocked, holder, waiter):
    try:
        require_stopped()
    except AssertionError as error:
        raise AssertionError(f'{label} {scope=} {blocked=} {holder=} {waiter=}: {error}') from error


@contextmanager
def polling(command):
    proc = subprocess.Popen(command, start_new_session=True, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=os.environ | {'LEAN_NUM_THREADS': '2'})
    try:
        yield proc
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def scans():
    # Reopening also reads the cursor, before signal handlers are installed.
    # On an empty roster require a quiet interval and check the completed
    # visit in stdout as well. For charged work use a committed advance.
    return int(subprocess.check_output(client + ['-d', 'ledger_b', '-c',
               "SELECT seq_scan+idx_scan FROM pg_stat_user_tables WHERE schemaname="
               "'hydra_resource_reserved' AND relname='trigger_cursor'"], timeout=5))


def quiet_after(counter, previous, proc):
    # Separate a real pause from the idle gaps between psql subprocesses.
    since = None

    def quiet():
        nonlocal since
        if counter() <= previous or not idle():
            since = None
            return False
        if since is None:
            since = time.monotonic()
        return time.monotonic() - since >= 0.7

    wait_for(quiet, proc)


def roster_stop(scope, blocked):
    require_stopped()
    before = scans()
    with polling(roster_command) as proc:
        quiet_after(scans, before, proc)
        stop_after_scan(proc, scope, blocked)


def stop_after_scan(proc, scope, blocked):
    with table_lock('ledger_b', 'trigger_cursor') as (holder, release):
        assert not blocked_backend(holder)
        waiter = None
        if blocked:
            wait_for(lambda: blocked_backend(holder), proc)
            waiter = blocked_backend(holder)
            assert waiter
        started = time.monotonic()
        if scope == 'main':
            proc.terminate()
        else:
            os.killpg(proc.pid, signal.SIGTERM)
        if blocked:
            signal_boundary('roster-b', proc, scope, holder, waiter)
        release()
        stdout, stderr = proc.communicate(timeout=12)
        elapsed = time.monotonic() - started
        check_exit('roster-b', scope, blocked, holder, waiter)
        visits = stdout.splitlines()
        assert proc.returncode == 0 and visits and set(visits) == {'empty'}, (proc.returncode, stdout, stderr)
        if not blocked or scope == 'main':
            assert not stderr and len(visits) >= (2 if blocked else 1), (visits, stderr)
        else:
            assert not stderr or 'psql exited with status 143' in stderr, stderr
        print(f'H5 roster-b: {scope=}, {blocked=}, TERM to exit {elapsed:.3f}s, '
              f'{len(visits)} completed visits, diagnostic: {stderr.strip() or "none"}', flush=True)


def handshake_outage(label, cmd):
    # After a genuine verified TLS pass, redirect the next connection to
    # a local endpoint which never replies. Nothing reads past SSLRequest.
    # Hold the socket open until after process exit; this is *not* a refused
    # connect, an end-of-file error, nor a mock of the poller or SQL client.
    original = Path(services)
    old = original.read_text()
    temp = original.with_suffix('.new')

    def exchange(contents):
        with temp.open('x') as stream:
            temp.chmod(0o600)
            stream.write(contents)
        temp.replace(original)

    assert 'port=55441\n' in old and 'sslmode=verify-full\n' in old
    require_stopped()
    visits = scans() if label == 'roster-b' else last_lane_visits()
    with socket.socket() as listener, polling(cmd) as proc:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(12)
        try:
            counter = scans if label == 'roster-b' else last_lane_visits
            quiet_after(counter, visits, proc)
            exchange(old.replace('port=55441\n', f'port={listener.getsockname()[1]}\n'))
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(5)
                with conn.makefile('rb') as stream:
                    assert stream.read(8) == bytes.fromhex('0000000804d2162f'), 'expected PostgreSQL SSLRequest'
                    started = time.monotonic()
                    proc.terminate()
                    stdout, stderr = proc.communicate(timeout=20)
                    elapsed = time.monotonic() - started
                    assert not stream.read(1), 'client outlived poller'
            assert proc.returncode == 0, (proc.returncode, stderr)
            require_stopped()
            if label == 'roster-b':
                assert 'empty' in stdout.splitlines()
            assert 'timeout expired' in stderr, stderr
            print(f'H5 {label}: no server response, TERM to exit {elapsed:.3f}s, client timeout confirmed', flush=True)
        finally:
            exchange(old)


def charged_lock_comparison():
    # A live TCP peer is not an unreachable peer: keepalives cannot stop
    # a query waiting on a relation lock. Isolate a server *lock* limit
    # in the fixture service file. Never apply it to deployment.
    path = Path(services)
    original = path.read_text()
    assert 'options=' not in original and 'sslmode=verify-full\n' in original
    bounded = original.replace('sslmode=verify-full\n', 'sslmode=verify-full\noptions=-c lock_timeout=2500\n')

    def revision():
        return int(subprocess.check_output(client + ['-d', 'ledger_b', '-c',
                   'SELECT revision FROM hydra_resource_reserved.trigger_cursor'], timeout=5))

    def stop(label, args, database, table, limit):
        require_stopped()
        counter = revision if label == 'roster-b' else last_lane_visits
        before = counter()
        with polling(args) as proc:
            quiet_after(counter, before, proc)
            with table_lock(database, table) as (holder, release):
                wait_for(lambda: blocked_backend(holder), proc)
                waiter = blocked_backend(holder)
                assert waiter and proc.poll() is None
                start = time.monotonic()
                proc.terminate()
                if not limit:
                    # Twice the comparison budget, not a 90s shutdown test.
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        assert blocked_backend(holder) == waiter
                    else:
                        raise AssertionError((label, proc.communicate()))
                    release()
                out, error = proc.communicate(timeout=10)
                elapsed = time.monotonic() - start
                print('H5:', label, 'lock_timeout_ms', 2500 if limit else 0, holder, waiter,
                      'exit', proc.returncode, 'elapsed', round(elapsed, 3), error[-210:], flush=True)
                assert not proc.returncode, (out, error)
                if limit:
                    assert 'SQLSTATE 55P03' in error and 'due to lock timeout' in error, error
                    assert {r['pid'] for r in sessions()} == {holder}
                else:
                    assert not error
            require_stopped()
            if label == 'roster-b':
                # One registered B run, no other writers. Successful visits
                # must be visible in the reply *and* the persisted position.
                after = revision()
                advances = out.splitlines().count('invocation 1001 advanced')
                assert after - before == advances == out.splitlines().count('transferred'), (before, after, out, error)
                assert advances >= (1 if limit else 2), out
                print(f'H5: B cursor {before} -> {after}, {advances} completed visits', flush=True)

    config.write_text(json.dumps(json.loads(Path(profile).read_text()) | {'interval': 2500}))
    for label, args, database, table in [('scheduler', command, 'managed', 'pool'),
                                         ('roster-b', roster_command, 'ledger_b', 'trigger_cursor')]:
        for limit in (False, True):
            path.write_text(bounded if limit else original)
            try:
                stop(label, args, database, table, limit)
            finally:
                path.write_text(original)
            subprocess.run([reconciler, '--visit-roster', roster], check=True, timeout=12)
            subprocess.run(command + ['--once'], timeout=12, check=True)
            require_stopped()


# Test process-group delivery as a control, not the desired stop policy.
reconcile_config = config.with_name('stop-roster.json')
reconcile_config.write_text(json.dumps(json.loads(Path(roster).read_text()) | {'interval': 2500}))
roster_command = [reconciler, '--poll-roster', str(reconcile_config)]
if charged:
    charged_lock_comparison()
    sys.exit(0)

disconnect_control()
for active in (False, True):
    for target in ('main', 'group'):
        probe(target, active)
        # Another pass must be able to reopen all histories immediately.
        subprocess.run(command + ['--once'], timeout=10, check=True)
        require_stopped()

for active in (False, True):
    for target in ('main', 'group'):
        roster_stop(target, active)
config.write_text(json.dumps(json.loads(Path(profile).read_text()) | {'interval': 2500}))
for name, cmd in [('roster-b', roster_command), ('scheduler', command)]:
    handshake_outage(name, cmd)
    subprocess.run([reconciler, '--visit-roster', roster], check=True, timeout=12)
    subprocess.run(command + ['--once'], timeout=12, check=True)
    require_stopped()
    for db in ('ledger_a', 'ledger_b', 'managed'):
        assert subprocess.check_output(client + ['-d', db, '-c',
            'SELECT count(*) FROM hydra_resource_reserved.slot_grants'], timeout=5).strip() == b'0'
