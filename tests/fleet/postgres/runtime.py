"""One local lab. Only the lab owns child process groups and producer barriers."""

import json
import os
import signal
import socket
import subprocess
import time
from collections.abc import Mapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fixture import Inputs


@dataclass(frozen=True, kw_only=True)
class Options:
    load: bool
    expansion: bool
    migration: str
    parallel_journal: str | None
    historical_reads: bool
    outage: bool
    checkpoint: str | None
    entry: bool
    fallback: bool
    shutdown: bool
    charged_stop: bool
    accounting: bool
    reverse: str | None
    shared: bool
    listener_drain: bool
    gateway_lookup: bool
    budget: dict | None
    additions: list

    @property
    def settlement_audit(self):
        return self.shared or self.accounting or self.reverse == 'late'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def run(cmd, *, env=None):
    res = subprocess.run(cmd, text=True, capture_output=True, env=env)
    if res.returncode != 0:
        raise RuntimeError(f'Command {cmd} failed ({res.returncode}):\nstdout={res.stdout}\nstderr={res.stderr}')
    return res.stdout


def schedule_command(fleet, config=None):
    if config is None:
        config = fleet.cfg_files['shared-schedule.json']
    return [fleet.scheduler, 'schedule-managed-warm-shared-group', str(config), '--once']


def wait_for(pred, msg, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        val = pred()
        if val:
            return val
        time.sleep(0.1)
    raise RuntimeError(msg)


def wait_listener(proc, port, message):
    def listening():
        assert proc.poll() is None
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=1):
                return True
        except ConnectionRefusedError:
            return False

    wait_for(listening, message)


@dataclass(kw_only=True)
class Lab:
    options: Options
    paths: Mapping[str, str]
    work: Path
    service_file: str
    evaluator_env: dict[str, str]
    processes: list[subprocess.Popen] = field(default_factory=list, init=False)

    _launching: bool = field(default=False, init=False)
    _interrupted: bool = field(default=False, init=False)

    @classmethod
    def open(cls, inputs: Inputs, cleanup: ExitStack, work: Path, service_file: str):
        settings: dict[str, Any] = dict(inputs.data)
        if not inputs.flags.keys().isdisjoint(settings):
            raise ValueError("duplicate scenario flag")
        settings.update(inputs.flags)
        options = Options(**settings)
        work.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.pop('HYDRA_EVALUATOR_SQLITE', None)
        lab = cls(options=options, paths=inputs.paths, work=work, service_file=service_file, evaluator_env=env)
        # Register before the first launch. ExitStack also stops the children
        # if releasing a barrier fails or a later service fails to start.
        previous = signal.signal(signal.SIGTERM, lab.interrupt)
        cleanup.callback(signal.signal, signal.SIGTERM, previous)
        cleanup.callback(lab.stop)
        cleanup.callback(lab.release_barriers)
        return lab

    @property
    def psql(self):
        return self.paths['psql']

    def lean(self, source):
        return [self.paths['lean'], '--run', self.paths[source]]

    def write_json(self, name, data):
        path = self.work / name
        path.write_text(json.dumps(data))
        return path

    def nix_cfg(self, fn_name, args, *, renderer=None):
        command = self.paths['render'] if renderer is None else renderer
        name = f'args-{fn_name}.json' if renderer is None else 'expanded.json'
        arg_file = self.write_json(name, args)
        return json.loads(run([command, fn_name, str(arg_file)]))

    @property
    def pg_env(self):
        return os.environ | {'PGSERVICEFILE': self.service_file}

    def observe(self, *args, ok=True, services=None):
        proc = subprocess.run([self.paths['bash'], self.paths['observe'], *args],
                              capture_output=True, text=True,
                              env=os.environ | {'PGSERVICEFILE': self.service_file if services is None else services})
        assert (proc.returncode == 0) == ok, proc.stderr
        return json.loads(proc.stdout) if proc.stdout else None

    def service_rows(self, db, sql):
        # These checks exercise the configured service route, not the local socket.
        return run([self.psql, 'service=' + db, '-tAc', sql], env=self.pg_env).strip()

    def sql_command(self, db, sql):
        return [self.psql, '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', db, '-c', sql]

    def read_rows(self, db, sql):
        return run(self.sql_command(db, sql))

    def capture(self, cmd, **kwargs):
        return self.spawn(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs)

    def blocked(self, proc, db, sql, *, seconds=15, message='missing lock wait'):
        def check():
            if proc.poll() is not None:
                raise AssertionError(('operation ended before lock observation', proc.returncode, proc.communicate()))
            return self.read_rows(db, sql).strip()

        backend = wait_for(check, message, seconds=seconds)
        assert backend.isdecimal()
        return int(backend)

    def barrier(self, db, relation, lock, tag, *, seconds, observe_db=None):
        proc = self.capture(self.sql_command(db, f"BEGIN; SET application_name='{tag}'; "
                            f"LOCK TABLE {relation} IN {lock} MODE; SELECT pg_sleep(60); ROLLBACK"))
        query = f"SELECT pid FROM pg_stat_activity WHERE application_name='{tag}' AND wait_event='PgSleep'"
        pid = self.blocked(proc, observe_db or db, query, seconds=seconds, message=f'missing {tag}')
        return pid, proc

    def release_lock(self, db, pair):
        pid, proc = pair
        cancelled = self.read_rows(db, f"SELECT pg_cancel_backend(pid) FROM pg_stat_activity "
                                   f"WHERE pid={pid} AND wait_event='PgSleep'")
        assert cancelled.strip() == 't'
        assert proc.wait(timeout=5) != 0

    def interrupt(self, signum, _frame):
        # The outer timeout allows five seconds, less than a reader barrier.
        # Stop every isolated group now, before unwinding any executor. Do
        # not wait here: a signal can interrupt Popen or a locked wait().
        self._interrupted = True
        for proc in self.processes:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        if not self._launching:
            raise SystemExit(128 + signum)

    def spawn(self, cmd, **kwargs):
        # All launches happen on the main thread. If SIGTERM arrives between
        # fork and registration, finish recording the group before exiting.
        self._launching = True
        try:
            proc = subprocess.Popen(cmd, process_group=0, **kwargs)
            self.processes.append(proc)
        finally:
            self._launching = False
            if self._interrupted:
                self.interrupt(signal.SIGTERM, None)
        return proc

    def release_barriers(self):
        for name in ('b.nix.before-first', 'b.nix.delay', 'slow'):
            (self.work / name).unlink(missing_ok=True)
        for src in (self.work / 'a.nix', self.work / 'b.nix', self.work / 'b.nix.late' / 'b.nix'):
            if src.parent.exists():
                src.with_suffix('.nix.release').write_text('go\n')
                src.with_suffix('.nix.done').write_text('done\n')

    def stop(self):
        # Producers may outlive a listener. Every tracked child is the
        # leader of its own process group, never the driver's group.
        for proc in self.processes:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + 3
        for proc in self.processes:
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
