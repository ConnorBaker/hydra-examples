"""Locally serialized 2+1 evaluator experiment. Not the EC2 fleet actuator.

Every HAProxy backend must start with surge disabled. One protected state file
binds all routes; a lost command response is never a retirement proof.
"""
import csv
from dataclasses import asdict
import fcntl
import os
from pathlib import Path
import socket
import time

from listener_drain import canonical, require
from static_operator import decode, private, publish, read


class Routes:
    """A dedicated, trusted local HAProxy admin socket; no remote commands."""
    def __init__(self, path):
        self.path = str(path)

    def query(self, command):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(3)
            sock.connect(self.path)
            sock.sendall((command + '\n').encode())
            sock.shutdown(socket.SHUT_WR)
            with sock.makefile() as response:
                return response.read().strip()

    def observe(self, addresses):
        data = self.query('show stat')
        require(data.startswith('# pxname,'), 'wrong HAProxy response')
        rows = [r for r in csv.DictReader(data[2:].splitlines()) if r['pxname'] == 'listeners']
        by_name = {r['svname']: r for r in rows}
        require(len(rows) == len(by_name) and set(by_name) == {'FRONTEND', 'BACKEND', *addresses}
                and by_name['FRONTEND']['status'] == 'OPEN', 'unexpected evaluator proxy')
        result = {}
        for name, addr in addresses.items():
            r = by_name[name]
            require(r['type'] == '2' and r['addr'] == addr and int(r['weight']) > 0, 'wrong evaluator backend')
            result[name] = ('enabled' if r['status'] == 'UP' and r['check_status'] == 'L4OK'
                            else 'disabled' if r['status'] == 'MAINT' else 'unavailable')
        return result

    def expose(self, enable):
        reply = self.query('set server listeners/surge state ' + ('ready' if enable else 'maint'))
        require(not reply, 'unconfirmed evaluator route change')


class ServicePool:
    """One pass observes both floor processes and changes at most one resource."""
    def __init__(self, floor, surge, proxies, path):
        private(path.parent, directory=True)
        self.floor, self.surge, self.path = floor, surge, path
        self.proxies = tuple(proxies)
        paths = [p.path for p in self.proxies]
        require(paths and all(Path(k).is_absolute() and str(Path(k).resolve()) == k for k in paths)
                and len(set(paths)) == len(paths), 'ambiguous proxy set')
        require(len(floor) == 2 and all(x.role == 'floor' for x in floor) and surge.role == 'surge',
                'expected two permanent listeners and one surge listener')
        services = dict(left=floor[0], right=floor[1], surge=surge)
        self.addresses = {name: svc.address for name, svc in services.items()}
        require(len(set(self.addresses.values())) == 3 and all(
            x.binding == surge.binding and x.executable == surge.executable for x in floor), 'mixed pool')
        self.layout = dict(units={key: [svc.unit, svc.address] for key, svc in services.items()},
                           proxies=paths)
        self.cooling = None

    def save(self, phase, target=None, proof=None, *, initial=False):
        publish(self.path, dict(phase=phase, layout=self.layout, authority=self.surge.authority,
                                epoch=self.surge.epoch, target=target, proof=proof), advance=not initial)

    def initialize(self):
        require(self.surge.state() == 'inactive' and all(
            r.observe(self.addresses)['surge'] == 'disabled' for r in self.proxies),
                'surge is not cold')
        self.save('cold', initial=True)

    def step(self, quiet_seconds=60):
        # A supervisor may start its successor while the old process is still
        # unwinding. Lock the directory, not the atomically replaced record.
        fd = os.open(self.path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self._step(quiet_seconds)
        except BaseException:
            self.cooling = None
            raise
        finally:
            os.close(fd)

    def _step(self, quiet_seconds):
        previous, self.cooling = self.cooling, None
        current = decode(read(self.path))
        phase, target, proof = current['phase'], current['target'], current['proof']
        require(current['layout'] == self.layout and current['authority'] == self.surge.authority
                and canonical(current['epoch']) == canonical(self.surge.epoch), 'wrong service pool record')
        try:
            routes = [(p, p.observe(self.addresses)) for p in self.proxies]
        except (TimeoutError, FileNotFoundError, ConnectionError):
            # A failed admin connection does not prove the data path is down.
            return 'waiting-route'
        withdrawn = all(r['surge'] == 'disabled' for _, r in routes)
        if any(r['left'] != 'enabled' or r['right'] != 'enabled' for _, r in routes):
            return 'waiting-floor'
        peers = [x.inspect() for x in self.floor]
        ids = tuple(x.instance for x, _ in peers)
        require(len(set(ids)) == 2 and not any(r['draining'] for _, r in peers), 'invalid floor listeners')
        free = sum(r['quiescent'] for _, r in peers)
        state = self.surge.state()
        if phase == 'cold':
            require(state == 'inactive' and withdrawn and target is None and proof is None,
                    'unexpected cold service')
            if free:
                return 'floor'
            # Do not repeat a lost start. A crash before Start requires review.
            self.save('starting')
            self.surge.start()
            return 'starting'
        if phase == 'confirmed' and state == 'inactive':
            require(withdrawn and target and proof, 'unconfirmed previous removal')
            self.save('cold')
            return 'retired'
        if state in ('activating', 'deactivating'):
            return 'waiting-unit'
        require(state == 'active', 'ambiguous service state; reconcile without restarting')
        if phase == 'starting':
            with socket.socket() as probe:
                probe.settimeout(1)
                if probe.connect_ex(('127.0.0.1', self.surge.port)) != 0:
                    return 'waiting-unit'
        identity, report = self.surge.inspect()
        require(identity.instance not in ids, 'duplicate listener instance')
        if phase == 'starting':
            require(withdrawn and not report['draining'] and target is None and proof is None,
                    'unexpected startup')
            self.save('online', asdict(identity))
            return 'identified'
        require(canonical(asdict(identity)) == canonical(target), 'changed surge process')
        if phase == 'online':
            require(not report['draining'] and proof is None, 'unowned drain')
            for proxy, view in routes:
                if view['surge'] == 'disabled':
                    proxy.expose(True)
                    return 'enabling'
            if any(r['surge'] != 'enabled' for _, r in routes) or free != 2:
                return 'serving'
            now = time.monotonic()
            key = (ids, identity)
            since = previous[1] if previous and previous[0] == key else now
            if now - since < quiet_seconds:
                self.cooling = key, since
                return 'cooling'
            self.save('withdrawing', target)
            return 'withdrawing'
        require(phase in ('withdrawing', 'confirmed'), 'unexpected pool state')
        # Never infer the rest of the route set from the previous pass or a
        # successful command response. A proxy may have restarted in between.
        for proxy, view in routes:
            if view['surge'] != 'disabled':
                proxy.expose(False)
                return 'disabling'
        if phase == 'withdrawing':
            if not report['draining']:
                self.surge.fence(identity)
                return 'fenced'
            if not report['safeToRemove']:
                return 'draining'
            self.save('confirmed', target, report['drainReceipt'])
            return 'confirmed'
        self.surge.remove(identity, proof)
        return 'stopping'
