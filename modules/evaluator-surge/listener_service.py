"""Experimental single-owner retirement of a LOCAL, withdrawn surge listener.

No systemctl stop by unit name. No host shutdown. The caller owns routing,
minimum capacity and the reviewed, in-process, non-restarting service template.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess

from listener_drain import check_report, require


@dataclass(frozen=True)
class Identity:
    invocation: str
    pid: int
    unit: str
    address: str
    authority: str
    epoch: int
    instance: str


def exclusive_listener(pid, port):
    """One IPv4 loopback listener on this port, in this namespace, owned by pid."""
    proc = Path(f'/proc/{pid}')
    require((proc / 'ns/net').samefile('/proc/self/ns/net'), 'unexpected listener namespace')
    listeners = []
    for family in ('tcp', 'tcp6'):
        table = proc / 'net' / family
        if family == 'tcp6' and not table.exists():
            continue
        for line in table.read_text().splitlines()[1:]:
            row = line.split()
            addr, number = row[1].split(':')
            if row[3] == '0A' and int(number, 16) == port:
                listeners.append((addr, row[9]))
    require(len(listeners) == 1 and listeners[0][0] == '0100007F', 'ambiguous listener socket')
    expected = f'socket:[{listeners[0][1]}]'
    for fd in (proc / 'fd').iterdir():
        try:
            if os.readlink(fd) == expected:
                return
        except FileNotFoundError:
            continue  # A different file descriptor closed during inspection.
    raise ValueError('wrong listener socket owner')


class FloorListener:
    """Observe a private listener without granting the pool removal operations."""
    role = 'floor'

    def __init__(self, unit, port, config, executable):
        require(re.fullmatch(f'hydra-evaluator-{self.role}-[a-z0-9-]+[.]service', unit), 'wrong listener role')
        self.unit, self.port = unit, port
        self.address = f'127.0.0.1:{port}'
        self.config = config
        self.executable = executable
        self.binding = Path(config).read_bytes()
        cfg = json.loads(self.binding)
        self.authority = cfg['prelaunchAuthority']
        self.epoch = cfg['postgresJournal']['epoch']
        require(not {'managedIets', 'listenerInstance', 'sqlite', 'journal'}.intersection(cfg)
                and re.fullmatch('hydra-journal-v1:[0-9a-f]{64}', self.authority)
                and type(self.epoch) is int and self.epoch >= 0, 'unsupported evaluator lifetime')

    def supervisor(self):
        props = ['ActiveState', 'SubState', 'MainPID', 'InvocationID', 'Restart', 'NRestarts', 'ControlGroup']
        raw = subprocess.check_output(['systemctl', 'show', '-p', ','.join(props), self.unit], text=True, timeout=10)
        obs = dict(line.split('=', 1) for line in raw.splitlines())
        require(obs['Restart'] == 'no' and obs['NRestarts'] == '0' and obs['ActiveState'] == 'active'
                and obs['SubState'] == 'running' and re.fullmatch('[0-9a-f]{32}', obs['InvocationID'])
                and obs['ControlGroup'].endswith('/' + self.unit), 'unstable evaluator service')
        pid = int(obs['MainPID'])
        require(pid > 1 and Path(f'/proc/{pid}/cgroup').read_text().splitlines() == ['0::' + obs['ControlGroup']]
                and Path(f'/proc/{pid}/exe').resolve().name == 'hydra-lean-evaluator'
                and Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')[1:] == [
                    b'--serve-postgres', os.fsencode(self.config), self.address.encode(), b'']
                and Path(self.config).read_bytes() == self.binding, 'unexpected listener process')
        exclusive_listener(pid, self.port)
        return pid, obs['InvocationID']

    def control(self, expected=None, drain=False):
        require(not drain or (self.role == 'surge' and expected), 'missing surge listener instance')
        target = ['--expected-instance', expected] if expected else []
        result = subprocess.run([self.executable, '--drain-listener' if drain else '--inspect-listener',
                                 self.config, self.address, *target], text=True, capture_output=True, timeout=12)
        if result.returncode and not (drain and result.returncode == 1 and
                                      'wait for completion before removal' in result.stderr):
            result.check_returncode()
        report = check_report(json.loads(result.stdout), self.authority, self.epoch, expected)
        require(not drain or (report['draining'] and report['safeToRemove'] == (result.returncode == 0)),
                'unconfirmed listener fence')
        return report

    @contextmanager
    def pinned(self, identity):
        require((identity.unit, identity.address, identity.authority, identity.epoch) ==
                (self.unit, self.address, self.authority, self.epoch), 'wrong listener binding')
        fd = os.pidfd_open(identity.pid)
        try:
            require(self.supervisor() == (identity.pid, identity.invocation), 'changed systemd invocation')
            yield fd
        finally:
            os.close(fd)

    def inspect(self):
        pid, invocation = self.supervisor()
        report = self.control()
        require((pid, invocation) == self.supervisor(), 'inspection crossed a restart')
        identity = Identity(invocation, pid, self.unit, self.address, self.authority, self.epoch,
                            report['listenerInstance'])
        return identity, report


class LocalSurge(FloorListener):
    role = 'surge'

    def state(self):
        return subprocess.check_output(['systemctl', 'show', '-p', 'ActiveState', '--value', self.unit],
                                       text=True, timeout=10).strip()

    def start(self):
        subprocess.run(['systemctl', 'start', self.unit], check=True, timeout=20)

    def fence(self, identity):
        with self.pinned(identity):
            return self.control(identity.instance, drain=True)

    def remove(self, identity, receipt):
        with self.pinned(identity) as fd:
            report = self.control(identity.instance)
            require(receipt and report['safeToRemove'] and report['drainReceipt'] == receipt,
                    'live listener does not confirm receipt')
            require(self.supervisor() == (identity.pid, identity.invocation), 'changed after confirmation')
            exited = select.poll()
            exited.register(fd, select.POLLIN)
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            require(exited.poll(10000), 'no exit observation; do not escalate')
