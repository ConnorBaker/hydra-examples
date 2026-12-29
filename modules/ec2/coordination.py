"""One elected capacity pass; no timeout-based replay of external actions."""
from contextlib import contextmanager
from copy import copy
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time

from static_operator import canonical, decode, digest, matches, password, private, publish, read, require


# Session locks, not transaction locks: intent must commit *before* the call.
# No connection pool, transparent reconnect, or long-running SQL transaction.
OWNER = 71564372
GATE = 71564373  # also used by the controller timer in gate.nix


def seed(state, destination, inventory):
    """Make a private local standby directory. Never copy the bootstrap bundle."""
    private(state, directory=True)
    private(state / 'inputs', directory=True)
    destination.mkdir(mode=0o700)  # never overlay a witness, even on retry
    (destination / 'inputs').mkdir(mode=0o700)
    publish(destination / 'inventory.json', inventory)
    # capacity.json last: an interrupted export cannot elect from a partial
    # bundle. This is an authenticated copy, not a new initial checkpoint.
    for item in ('identity', 'known_hosts', 'expected-account', 'preparing.json', 'completed.json', 'public.json',
                 'inputs/observer-password', 'inputs/ca.pem', 'capacity-password', 'progress.json', 'capacity.json'):
        data = read(state / item)
        with (destination / item).open('x') as dest:
            os.fchmod(dest.fileno(), 0o600)
            dest.write(data)
            dest.flush()
            os.fsync(dest.fileno())
    for path in (destination / 'inputs', destination, destination.parent):
        fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def forward(io):
    """Independent per-pass forward; the bootstrap tunnel need not survive."""
    require(io.managed, 'capacity forwarding requires managed-ec2')
    route = io.database_env()['PGHOST']
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = str(reserve.getsockname()[1])
    with tempfile.TemporaryDirectory() as scratch:
        ready = Path(scratch) / 'ready'
        args = io.ssh.postgres_forward(io.targets[io.control], route, port, signal_ready=True)
        with subprocess.Popen(args, cwd=scratch, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as ssh:
            try:
                end = time.monotonic() + 35
                while not ready.exists():
                    require(ssh.poll() is None and time.monotonic() < end, 'controller forward unavailable')
                    time.sleep(.1)
                require(ssh.poll() is None, 'lost controller forward')
                io.port = port
                yield
            finally:
                io.port = '15432'
                ssh.terminate()
                try:
                    ssh.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    ssh.kill()


def connect(io):
    import psycopg2
    env = io.database_env()
    return psycopg2.connect(user='hydra_capacity', dbname='managed',
                            password=password(io.state / 'capacity-password'),
                            host=env['PGHOST'], hostaddr=env['PGHOSTADDR'], port=env['PGPORT'],
                            sslmode='verify-full', sslrootcert=env['PGSSLROOTCERT'], connect_timeout=10,
                            target_session_attrs='read-write', application_name='hydra-capacity',
                            options='-c statement_timeout=105000 -c idle_session_timeout=300000 '
                                    '-c synchronous_commit=on -c search_path=pg_catalog')


class Journal:
    """Single mutable row with a monotonic fence and independent local witness."""
    def __init__(self, io, cursor):
        self.io, self.cursor = io, cursor
        self.path = io.state / 'capacity.json'
        self.version = None
        self.last_proof = None

    def elect(self):
        self.cursor.execute('SELECT pg_try_advisory_lock(%s)', (OWNER,))
        return self.cursor.fetchone()[0]

    def prove(self, *, force=False):
        # Never try to re-acquire the lock. Check this backend's original
        # bigint key (high word 0, low word OWNER, objsubid 1) in place.
        now = time.monotonic()
        # Even a 240s SSH timeout starting just below this threshold
        # leaves 30s of the server's 300s idle limit for local work.
        if force or self.last_proof is None or now - self.last_proof >= 30:
            self.cursor.execute("""SELECT EXISTS (SELECT FROM pg_locks
                WHERE locktype='advisory' AND pid=pg_backend_pid() AND granted
                  AND mode='ExclusiveLock' AND classid=0 AND objid=%s AND objsubid=1)""", (OWNER,))
            require(self.cursor.fetchone()[0] is True, 'lost capacity election')
            self.last_proof = now

    def interlock(self):
        # Every deployed managed host-group timer uses the same database and
        # key. Controller loss releases its session, not a timer on another VM.
        self.cursor.execute('SELECT pg_advisory_lock(%s)', (GATE,))

    def witness(self, document):
        return dict(version=self.version, binding=document['binding'],
                    digest=hashlib.sha256(canonical(document).encode()).hexdigest())

    def load(self):
        self.cursor.execute('SELECT version, document::text FROM fleet_capacity.current WHERE singleton')
        row = self.cursor.fetchone()
        require(row is not None, 'capacity not tracked; do not reconstruct missing state')
        self.version, raw = row
        document = decode(raw)
        require(self.path.exists() or self.path.is_symlink(), 'missing local capacity witness; use a verified replica')
        old = decode(read(self.path))
        require(isinstance(old, dict) and old.keys() == {'version', 'digest', 'binding'}
                and digest(old['digest']) and digest(old['binding'])
                and type(old['version']) is int and 0 < old['version'] <= self.version
                and old['binding'] == document['binding']
                and (old['version'] < self.version or matches(old, self.witness(document))),
                'capacity rollback, foreign binding or legacy checkpoint')
        # Never let the standby overwrite a newer progress floor with its
        # stale backup. Independently validate BOTH against live evidence.
        op = self.io.operator
        if not matches(document['progress'], decode(read(op.progress))):
            with tempfile.TemporaryDirectory(dir=self.io.state) as tmp:
                remote = copy(op)
                remote.progress = Path(tmp) / 'progress.json'
                publish(remote.progress, document['progress'])
                completed = decode(read(op.completed))
                remote.check_progress(completed)
                op.check_progress(completed, advance=True)
        if old['version'] < self.version:
            publish(self.path, self.witness(document), advance=True)
        return document

    def save(self, state, *, initial=False):
        # Session loss is fatal: never acquire a new connection to complete a
        # previously elected pass. A lost commit reply cannot dispatch an RPC.
        document = dict(state, progress=decode(read(self.io.operator.progress)))
        encoded = canonical(document)
        if initial:
            require(not (self.path.exists() or self.path.is_symlink()), 'already tracking worker capacity')
            self.cursor.execute('''INSERT INTO fleet_capacity.current (singleton, version, document)
                                 VALUES (true, 1, %s::jsonb) ON CONFLICT DO NOTHING RETURNING version''', (encoded,))
        else:
            self.cursor.execute('''UPDATE fleet_capacity.current SET version=version+1, document=%s::jsonb
                                 WHERE singleton AND version=%s AND document->>'binding'=%s
                                 RETURNING version''', (encoded, self.version, state['binding']))
        row = self.cursor.fetchone()
        require(row is not None, 'capacity already tracked or lost writer fence')
        self.version, = row
        if (state.get('change') or {}).get('phase') in ('starting', 'stopping'):
            # The final operation of this pass is a single <=45s provider CLI call.
            # A hard loss of the replica can strand an idle backend behind
            # the surviving controller's SSH forward long after the host is
            # gone. Bound this lock lifetime on the database side. Losing
            # the lock never permits replaying the committed intent.
            self.cursor.execute("SET idle_session_timeout = '65s'")
        publish(self.path, self.witness(document), advance=not initial)


@contextmanager
def elected(io):
    with forward(io):
        db = connect(io)
        try:
            db.autocommit = True
            with db.cursor() as cur:
                journal = Journal(io, cur)
                yield journal if journal.elect() else None
        finally:
            db.close()  # releases both advisory locks, even after an exception
