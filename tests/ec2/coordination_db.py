"""Real PG locks, reconnect barriers, privilege boundaries and version guards."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
from shutil import copyfile
import subprocess
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import psycopg2

import coordination as c
import distributed
import observer
import service_pool


def grant(db):
    db.execute('''
      CREATE ROLE hydra_managed_owner NOLOGIN;
      CREATE ROLE hydra_control LOGIN;
      CREATE ROLE hydra_worker LOGIN;
      CREATE ROLE hydra_capacity LOGIN NOINHERIT;
      CREATE ROLE hydra_observer LOGIN NOINHERIT;
      GRANT hydra_managed_owner TO hydra_control, hydra_worker;
      ALTER DATABASE managed OWNER TO hydra_managed_owner;
      REVOKE CONNECT ON DATABASE managed FROM PUBLIC;
      GRANT CONNECT ON DATABASE managed TO hydra_observer;
      SET ROLE hydra_control;
      ALTER DEFAULT PRIVILEGES GRANT ALL ON SCHEMAS TO hydra_managed_owner;
      ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO hydra_managed_owner;
      CREATE SCHEMA fleet_evidence;
      GRANT USAGE ON SCHEMA fleet_evidence TO hydra_observer;
      CREATE SCHEMA hydra_realization_registration;
      CREATE TABLE hydra_realization_registration.bindings (request_id int);
      CREATE SCHEMA hydra_resource_reserved;
      CREATE TABLE hydra_resource_reserved.slot_grants (held boolean);
      CREATE TABLE hydra_resource_reserved.recoverable_requests (request_id int, generation int, state text);
      CREATE SCHEMA hydra_executor_directory;
      CREATE TABLE hydra_executor_directory.roles
        (claimant int, revision int, worker bytea, host bytea, port int, draining boolean);
    ''')
    db.execute('RESET ROLE')
    command = [*observer.PSQL, '-U', 'hydra_control', '-d', 'managed', '-1', '-v', 'fleet_database=managed',
               '-f', Path(observer.__file__).with_name('grant-capacity.sql')]
    # A later failure must roll back the entire file, including CONNECT.
    failed = subprocess.run([*command, '-c', 'SELECT * FROM fleet_capacity.force_rollback'],
                            capture_output=True, text=True)
    assert failed.returncode and 'force_rollback' in failed.stderr, failed
    db.execute("""SELECT to_regnamespace('fleet_capacity') IS NULL,
                         to_regclass('fleet_evidence.capacity') IS NULL,
                         NOT has_database_privilege('hydra_capacity', 'managed', 'CONNECT')""")
    assert db.fetchone() == (True, True, True)
    subprocess.run(command, check=True)


def fails(error, operation, message=None):
    try:
        operation()
    except error as exc:
        if message is not None:
            assert str(exc) == message, exc
    else:
        raise AssertionError(f'Expected {error}')


with ExitStack() as stack:
    def session(user='hydra_capacity', name=''):
        db = psycopg2.connect(dbname='managed', user=user, application_name=name)
        stack.callback(db.close)
        db.autocommit = True
        return db.cursor()

    def disconnect(conn):
        # close() returns before the backend necessarily leaves pg_stat_activity
        # or releases its session locks. Never retry the actual election/sample.
        pid = conn.get_backend_pid()
        conn.close()
        deadline = time.monotonic() + 3
        while True:
            root.execute('SELECT 1 FROM pg_stat_activity WHERE pid=%s', (pid,))
            if root.fetchone() is None:
                return
            assert time.monotonic() < deadline, f'backend {pid} still present'
            time.sleep(0.01)

    root = session('lab')
    grant(root)
    ca, cb = session(), session()
    for user in ('hydra_worker', 'hydra_observer'):
        cur = session(user)
        for sql in ('SELECT * FROM fleet_capacity.current', 'UPDATE fleet_capacity.current SET version=8'):
            fails(psycopg2.errors.InsufficientPrivilege, lambda: cur.execute(sql))
    for sql in ('DELETE FROM fleet_capacity.current', 'SELECT * FROM hydra_resource_reserved.slot_grants',
                'UPDATE hydra_resource_reserved.slot_grants SET held=true'):
        fails(psycopg2.errors.InsufficientPrivilege, lambda: cb.execute(sql))

    floor, timer = session('hydra_control', 'hydra-pool-first'), session('hydra_control')
    reader = session('hydra_observer')
    fails(psycopg2.errors.InsufficientPrivilege, lambda: reader.execute('SELECT * FROM hydra_resource_reserved.slot_grants'))

    def sample(selected, pending, charged, *, online=True):
        timer.execute(service_pool.SAMPLE, (['hydra-pool-first'],))
        assert timer.fetchone() == (True, pending, charged, ['hydra-pool-first'] if online else [])
        reader.execute('SELECT selected, pending, charged, routes FROM fleet_evidence.capacity')
        assert reader.fetchall() == [(selected, pending, charged, [])]

    floor.execute('SELECT 1')
    sample(0, 0, 0)
    floor.execute('INSERT INTO hydra_realization_registration.bindings VALUES (9)')
    sample(1, 1, 0)
    floor.execute('INSERT INTO hydra_resource_reserved.slot_grants VALUES (true),(false)')
    sample(1, 1, 1)
    disconnect(floor.connection)
    sample(1, 1, 1, online=False)
    # Request 9 is selected but unreserved. A terminal generation must not
    # hide a later pending one, or turn one selection into two selections.
    timer.execute("""INSERT INTO hydra_realization_registration.bindings VALUES (2),(3),(4),(5);
        INSERT INTO hydra_resource_reserved.recoverable_requests VALUES
          (2,0,'succeeded'),(2,1,'pending'),(3,0,'failed'),(4,0,'cancelled'),(5,0,'succeeded')""")
    sample(5, 2, 1, online=False)
    timer.execute("UPDATE hydra_resource_reserved.recoverable_requests SET state='succeeded'")
    sample(5, 1, 1, online=False)

    def replica(cur):
        state = Path(stack.enter_context(TemporaryDirectory()))
        progress = state / 'progress.json'
        c.publish(progress, {'test': 0})
        return c.Journal(SimpleNamespace(state=state, operator=SimpleNamespace(progress=progress)), cur)
    a, b = replica(ca), replica(cb)
    assert a.elect() and not b.elect()
    member = dict(host='cold', port=20070, claimant='19')
    policy = dict(pool='pool', history='history', wireHistory='1' * 64, scope='scope', members=[member])
    actor, new_actor = 'a' * 32, 'b' * 32
    slot = dict(running=False, actor=actor, revision=1, stopped_boot='old')
    gate = dict(member, held=False, expectedWorker=None, drainRequested=False,
                directoryDraining=False, directoryWorker=actor, directoryRevision=1,
                directoryMatches=False, admitted=None, live=None, routeReachable=False, action='waitClosed')
    demand = dict(pending=1, charged=0, routes=[['19', '1', actor, 'cold', 20070, False]])
    provider_state, boot = 'stopped', 'old'
    calls = []

    @contextmanager
    def coordinate(io, *, initial):
        assert not initial
        conn = session().connection
        try:
            with conn.cursor() as cursor:
                j = c.Journal(io, cursor)
                io.backend = conn.get_backend_pid()
                yield j if j.elect() else None
        finally:
            disconnect(conn)

    for io in (a.io, b.io):
        io.managed = True
        io.owner = '123456789012'
        io.pins = []
        io.inventory = {'warm_workers': 0}
        io.control = 'survivor'
        io.targets = {'cold': 'i-1'}
        io.coordinate = lambda io=io, **kw: coordinate(io, **kw)
        io.checked = lambda: policy
        io.demand = lambda: demand
        io.operator.inspect = lambda _: dict(policy, status='ok', mode='inspect', members=[gate])
        io.operator.actor = lambda _: new_actor
        io.instance = lambda _: provider_state
        io.connected = lambda _: True
        io.boot_id = lambda _: boot
    binding = distributed.Capacity(a.io, a).binding
    data = dict(binding=binding, slots={'cold': slot}, change=None)
    a.save(data, initial=True)
    copyfile(a.path, b.path)
    b.path.chmod(0o600)
    original = b.path.read_bytes()
    a.interlock()
    timer.execute('SELECT pg_try_advisory_lock(%s)', (c.GATE,))
    assert timer.fetchone() == (False,)
    a.save(dict(data, change={'phase': 'closing'}))
    root.execute('SELECT pg_terminate_backend(%s,5000)', (ca.connection.get_backend_pid(),))
    assert root.fetchone() == (True,)
    assert b.elect()
    # A lost local witness does not license rebuilding the row with track.
    # A stale but malformed witness must not be auto-upgraded, either.
    b.path.unlink()
    fails(SystemExit, b.load, 'missing local capacity witness; use a verified replica')
    fails(SystemExit, lambda: b.save(data, initial=True), 'capacity already tracked or lost writer fence')
    assert not b.path.exists()
    for field, value in (('digest', ''), ('version', True), ('binding', 'a' * 64), ('extra', {})):
        c.publish(b.path, c.decode(original) | {field: value})
        rejected = b.path.read_bytes()
        fails(SystemExit, b.load, 'capacity rollback, foreign binding or legacy checkpoint')
        assert b.path.read_bytes() == rejected
        b.path.unlink()
    c.publish(b.path, c.decode(original))
    # Loss of both locks must NOT authorize a timer over a pending mutation.
    timer.execute('SELECT pg_try_advisory_lock(%s)', (c.GATE,))
    assert timer.fetchone() == (True,)
    timer.execute("SELECT document->'change'->>'phase' FROM fleet_capacity.current")
    assert timer.fetchone() == ('closing',)
    disconnect(timer.connection)
    b.interlock()
    assert b.load()['change'] == {'phase': 'closing'} and b.version == 2
    assert original != b.path.read_bytes()
    fails(psycopg2.OperationalError, lambda: a.save(data))
    assert a.version == 2
    # A new session cannot finish a stale command using an older version.
    b.save(data)
    b.version = 2
    fails(SystemExit, lambda: b.save(data), 'capacity already tracked or lost writer fence')
    assert b.load()['change'] is None and b.version == 3
    for edit in ("version=2", "document=jsonb_set(document,'{slots}','[]'::jsonb)"):
        root.execute('BEGIN')
        root.execute('UPDATE fleet_capacity.current SET ' + edit)
        root.execute('COMMIT')
        fails(SystemExit, b.load, 'capacity rollback, foreign binding or legacy checkpoint')
        root.execute('UPDATE fleet_capacity.current SET version=3')
    # An abandoned forward is invisible to SSH client keepalives. The
    # final SQL session is bounded at the writer before provider dispatch.
    root.execute('UPDATE fleet_capacity.current SET version=3, document=%s::jsonb',
                 (c.canonical(dict(data, progress={'test': 0})),))
    assert b.load()['change'] is None
    # A committed power phase reduces the backend lifetime even if the
    # SSH tunnel remains open. Test that separately in this disposable DB.
    b.save(dict(data, change={'worker': 'cold', 'phase': 'stopping'}))
    cb.execute('SHOW idle_session_timeout')
    assert cb.fetchone() == ('65s',)
    b.save(data)
    disconnect(cb.connection)

    # Run the production state machine under separate PostgreSQL sessions.
    # Only the provider, guest and Hydra endpoints are simulated here.
    def die(io, phase):
        root.execute("SELECT document->'change'->>'phase' FROM fleet_capacity.current")
        assert root.fetchone() == (phase,)
        root.execute('SELECT pg_terminate_backend(%s,5000)', (io.backend,))
        assert root.fetchone() == (True,)
        raise TimeoutError(phase)

    def run(replica):
        return distributed.capacity_round(replica.io, 'watch')

    def start(action, instance):
        assert (action, instance) == ('start-instances', 'i-1')
        calls.append('provider')
        assert run(b) == {'phase': 'standby'}
        root.execute('SELECT state FROM pg_stat_activity WHERE pid=%s', (a.io.backend,))
        assert root.fetchone() == ('idle',)
        die(a.io, 'starting')

    a.io.provider = start
    fails(TimeoutError, lambda: run(a), 'starting')
    stale = run(b)
    assert stale['change'] == dict(worker='cold', phase='starting') and stale['observed'] == 'stopped'
    provider_state = 'running'
    fails(SystemExit, lambda: run(b), 'no new boot since stop intent')
    boot = 'new'

    def listen(name, *, before_start, recovering):
        assert name == 'cold' and not recovering
        before_start()
        calls.append('listener')
        return new_actor

    def register(io, cfg, args):
        assert io is b.io and cfg['members'][0]['expectedWorker'] == new_actor
        assert args == f'register-managed-host-group "$cfg" 19 {new_actor} --once'
        calls.append('gate')
        gate.update(live=new_actor, admitted=new_actor, routeReachable=True, action='keepServing',
                    directoryRevision=2, directoryWorker=new_actor, directoryMatches=True)
        demand['routes'][0][1:3] = ['2', new_actor]
        die(io, 'admitting')

    b.io.listener = listen
    a.io.operator.apply = lambda action, renderer: calls.append((action, renderer))
    with patch.object(distributed, 'one_shot', register):
        fails(TimeoutError, lambda: run(b), 'admitting')
        assert run(a) == dict(worker='cold', phase='admitted', invocation=new_actor)
    assert calls == ['provider', 'listener', 'gate', ('checkpoint', 'survivor')]
    assert run(b) == dict(active=1, desired=1, charged=0, pending=1, change=None)
    assert a.path.read_bytes() == b.path.read_bytes()
    print('Verified independent locks, owner loss, stale CAS, rollback, grants and controller heartbeats')
    print('Verified two lost replies, standby takeover, same-boot refusal and a single admission')
