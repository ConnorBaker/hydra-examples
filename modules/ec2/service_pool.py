"""Local, unprivileged overflow for grouped VMs. No distributed authority.

Only a fresh *standby* hint suppresses work. Loss of a process, database
route, observation or file must not strand a spare in standby.
"""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

from host_identity import capacity_demand, unique_object


RUN = Path('/run')
HINT = Path('hydra-service-pool/standby')
PERIOD = 5
MAX_AGE = 15
COOLDOWN = 60

# Only peer liveness belongs to this deployment. Hydra, not a second
# interpretation of its tables, counts pending selections and charges.
PEERS = f"""
SELECT NOT pg_catalog.pg_is_in_recovery(), ARRAY(
    SELECT application_name FROM pg_catalog.pg_stat_activity
    WHERE datname = current_database() AND usename = current_user
      AND backend_type = 'client backend' AND application_name = ANY(%s)
      AND state IN ('idle','active')
      AND state_change > statement_timestamp() - interval '{MAX_AGE} seconds')
"""


def sample(cur, previous, started):
    # The bounded inspection may probe slow workers. A missing or late
    # observation can forgo standby, never justify parking a spare.
    raw = subprocess.check_output(['/run/current-system/sw/bin/hydra-scheduler-postgres',
                                   'inspect-managed-host-group', '/run/hydra-fleet/host-group.json'],
                                  timeout=max(0, started + PERIOD - time.monotonic()), stderr=subprocess.DEVNULL)
    view = capacity_demand(json.loads(raw, object_pairs_hook=unique_object))
    cur.execute(PEERS, (previous,))
    primary, seen = cur.fetchone()
    if time.monotonic() - started >= PERIOD:
        raise TimeoutError('stale sample')
    return primary, view['pending'], view['charged'], seen


def standby(path, now):
    try:
        return 0 <= now - float(path.read_text()) < MAX_AGE
    except (OSError, ValueError):
        return False


class Capacity:
    """First spare wakes for one request, second for two. Any lost peer
    ahead of us in the order overrides thresholds. Never newly park under
    demand. Gaps reset the continuous quiet period.
    """
    def __init__(self, previous, path=RUN / HINT):
        self.previous = sorted(previous)
        self.path = path
        self.last = self.quiet = None

    def resume(self):
        self.last = self.quiet = None
        self.path.unlink(missing_ok=True)

    def update(self, sample, now):
        primary, pending, held, seen = sample
        if not primary or sorted(seen) != self.previous or max(pending, held) >= len(self.previous) - 1:
            self.resume()
            return
        if self.last is None or now - self.last >= MAX_AGE:
            self.resume()
        self.last = now
        if not standby(self.path, now):
            if pending or held:
                self.quiet = None
                return
            if self.quiet is None:
                self.quiet = now
            if now - self.quiet < COOLDOWN:
                return
        temp = self.path.with_suffix('.tmp')
        temp.write_text(str(now))
        temp.replace(self.path)


def healthy(units):
    # is-active's exit status alone means *any* unit was active.
    result = subprocess.run(['systemctl', 'is-active', *units], capture_output=True, timeout=2)
    return result.returncode == 0 and result.stdout.split() == [b'active'] * len(units)


def observe(name):
    import psycopg2
    units = os.environ['HYDRA_POOL_OBSERVED'].split()
    previous = ['hydra-pool-' + n for n in os.environ['HYDRA_POOL_PREVIOUS'].split()]
    capacity = Capacity(previous)
    capacity.resume()
    db = None
    failure = None
    while True:
        started = time.monotonic()
        try:
            if not healthy(units):
                raise RuntimeError('local service unavailable')
            if db is None:
                db = psycopg2.connect(service='managed', application_name='hydra-pool-' + name,
                                      connect_timeout=3, target_session_attrs='read-write')
                db.set_session(readonly=True, autocommit=True)
                with db.cursor() as cur:
                    cur.execute("SET statement_timeout = '3s'")
            with db.cursor() as cur:
                if previous:
                    capacity.update(sample(cur, previous, started), started)
                else:
                    cur.execute('SELECT 1')  # refresh this floor member's state_change
            if failure:
                print('Controller observation recovered')
                failure = None
        except Exception as exc:
            capacity.resume()
            if db is not None:
                db.close()
                db = None
            # Do not journal connection details or credentials.
            if type(exc).__name__ != failure:
                failure = type(exc).__name__
                print('Overflow observation unavailable:', failure)
        time.sleep(max(0, started + PERIOD - time.monotonic()))


def notify(status):
    address = os.environ['NOTIFY_SOCKET']
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(status.encode(), address)


class Supervisor:
    """One command in its original systemd cgroup. Only its parent signals
    it. TERM asks a Hydra poller to finish its pass; never kill its psql
    children or equate a clean exit with release of a remote assignment.
    """
    def __init__(self, unit, command, run=RUN, report=notify):
        self.planner = unit == 'hydra-planner'
        self.scheduler = unit == 'hydra-scheduler'
        self.hint = run / HINT
        self.asleep = run / 'hydra-scheduler-pool/asleep'
        self.available = run / 'hydra-planner-pool/available'
        self.command = command
        self.report = report
        self.child = None
        self.initial = True
        self.stopping = False

    def stop(self):
        if self.planner:
            self.available.unlink(missing_ok=True)
        if self.child is not None:
            self.child.terminate()
            status = self.child.wait()  # no forced timeout during pool scale-in
            self.child = None
            if status != 0 and not (self.planner and status == -signal.SIGTERM):
                raise RuntimeError(f'controller process failed during stop: {status}')

    def step(self, now):
        cold = not self.initial and standby(self.hint, now)
        if self.planner:
            cold = cold and self.asleep.exists()
        if self.child is None:
            if cold:
                return
            if self.scheduler:
                # Announce intent *before* checking the planner. If it has
                # already committed to stopping, wait for its next launch.
                self.asleep.unlink(missing_ok=True)
                if not self.available.exists():
                    return
            self.child = subprocess.Popen(self.command, env={
                k: v for k, v in os.environ.items() if k != 'NOTIFY_SOCKET'})
            self.started = now
            self.announced = False
            return
        if self.child.poll() is not None:
            raise RuntimeError(f'controller process exited unexpectedly: {self.child.returncode}')
        if not self.announced:
            if self.planner:
                self.available.touch()
            # A cold hint never skips the real initial exec on activation.
            ready = 'READY=1\n' if self.initial else ''
            self.report(ready + 'STATUS=Running controller process')
            self.initial = False
            self.announced = True
        if cold and now - self.started >= MAX_AGE:
            if self.planner:
                # Withdraw availability *before* rechecking scheduler state.
                # If it saw availability before our withdrawal, it has also
                # removed asleep, so we must not stop under that scheduler.
                self.available.unlink(missing_ok=True)
                if not self.asleep.exists():
                    self.available.touch()
                    return
            self.report('STATUS=Finishing last pass')
            self.stop()
            if self.scheduler:
                self.asleep.touch()
            self.report('STATUS=Standby')

    def run(self):
        def shutdown(*_):
            self.stopping = True
        signal.signal(signal.SIGTERM, shutdown)
        try:
            while not self.stopping:
                self.step(time.monotonic())
                time.sleep(1)
        finally:
            self.stop()


if __name__ == '__main__':
    if sys.argv[1] == 'observe':
        observe(sys.argv[2])
    elif sys.argv[1] == 'supervise':
        Supervisor(sys.argv[2], sys.argv[3:]).run()
    else:
        raise SystemExit(2)
