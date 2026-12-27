"""Separate local systemd incarnation test; does not send control via a Service."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import socket

from listener_service import LocalSurge


def service_trial(call, wait, journal, authority):
    root = Path('/run/postgres')
    config = root / 'local.json'
    producer = shutil.which('report-producer')
    unit = 'hydra-evaluator-surge-local.service'
    config.write_text(json.dumps(dict(postgresJournal=dict(service='journal', epoch=0,
                                     serviceFile=str(root / 'pg_service.conf')),
                                     profiles=[dict(key='local', source='/tmp/local.nix')],
                                     prelaunchAuthority=authority, reportAdmissionBytes=65536, iets=producer)))
    for path in (*root.iterdir(), root):
        shutil.chown(path, user='surge' if path.name == 'pg_service.conf' else 'root', group='surge')
        path.chmod(0o750 if path.is_dir() else 0o400 if path.name == 'pg_service.conf' else 0o640)
    service = LocalSurge(unit, 20060, str(config), shutil.which('hydra-evaluator-worker'))

    def serving():
        with socket.socket() as sock:
            return sock.connect_ex(('127.0.0.1', 20060)) == 0

    def start():
        call('systemctl', 'start', unit)
        wait(serving, 'local listener failed to start')
        identity, status = service.inspect()
        assert status['status'] == 'serving'
        return identity

    def inactive():
        return call('systemctl', 'show', '-p', 'ActiveState', '--value', unit) == 'inactive'

    def probe(op):
        return call('probe', '127.0.0.1', authority, op, 'local', '8', producer)

    def refuse(fn, expected):
        try:
            fn()
        except ValueError as error:
            assert str(error) == expected, error
        else:
            raise AssertionError('unsafe service action')

    identity = start()
    assert probe('start') == 'admitted'
    wait(lambda: journal().endswith('8|0|1|f'), 'local open attempt')
    prefix = probe('read')
    busy = service.fence(identity)
    assert busy['activeAttempts'] == [dict(invocation='8', attempt='0')] and not busy['safeToRemove']
    refuse(lambda: service.remove(identity, 'premature'), 'live listener does not confirm receipt')
    assert service.inspect()[0] == identity and prefix.startswith('open:')
    Path('/tmp/released').touch()
    wait(lambda: service.inspect()[1]['safeToRemove'], 'local producer still active')
    receipt = service.fence(identity)['drainReceipt']
    assert receipt and service.fence(identity)['drainReceipt'] == receipt
    service.remove(identity, receipt)
    wait(inactive, 'local service not stopped')
    replacement = start()
    assert replacement.instance != identity.instance and replacement.invocation != identity.invocation
    # Simulate PID reuse: even a descriptor for a live PID cannot authorize
    # an old service invocation, and the receipt must match the live drain.
    refuse(lambda: service.fence(replace(identity, pid=replacement.pid)), 'changed systemd invocation')
    assert service.inspect()[1]['status'] == 'serving'
    assert probe('start') == 'existing' and probe('read') == prefix.replace('open:', 'sealed:')
    assert Path('/tmp/launches').read_text().splitlines() == ['/tmp/local.nix']
    current = service.fence(replacement)['drainReceipt']
    refuse(lambda: service.remove(replacement, receipt), 'live listener does not confirm receipt')
    assert service.inspect()[0] == replacement
    service.remove(replacement, current)
    wait(inactive, 'replacement did not exit')
    assert journal() == '\n'.join(f'{n}|0|1|t' for n in range(1, 9))
    print('systemd: busy removal refused, exact pidfd exit, stale invocation and receipt refused, no relaunch')
