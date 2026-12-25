"""Three independent local HAProxy processes, two baseline services and a disposable third service."""
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from listener_pool import Routes, ServicePool
from listener_service import FloorListener, LocalSurge


def proxy_trial(call, wait, journal, authority):
    config = '/run/postgres/local.json'
    producer = shutil.which('report-producer')
    worker = shutil.which('hydra-evaluator-worker')
    floor = [FloorListener(f'hydra-evaluator-floor-{key}.service', port, config, worker)
             for key, port in [('left', 20062), ('right', 20063)]]
    slot = LocalSurge('hydra-evaluator-surge-slot.service', 20064, config, worker)
    proxies = [Routes(f'/run/listeners-{k}.sock') for k in 'abc']
    proxy, second, third = proxies
    units = [f'listener-proxy-{k}.service' for k in 'abc']
    record = Path('/var/lib/test-listeners/state.json')
    record.parent.mkdir(mode=0o700)

    def manager():
        # No in-memory authority: lose all process state after each mutation.
        return ServicePool(floor, slot, proxies, record)

    def probe(action, invocation, port=20060):
        return call('probe', '127.0.0.1', authority, action, 'local', str(invocation), producer,
                    env=os.environ | dict(PROBE_PORT=str(port)))

    def until(expected, *transient):
        def advance():
            outcome = manager().step(quiet_seconds=0)
            assert outcome in (expected, *transient), (expected, outcome)
            return outcome == expected
        wait(advance, expected)

    def lose(owner, operation, *transient, expected=None):
        # Lose only the *return* from the real operation. In particular a
        # timeout from the underlying system must not satisfy this test.
        execute = getattr(owner, operation)
        lost = TimeoutError('discarded successful reply')

        def interrupted(*args):
            if expected is not None:
                assert args == expected, (operation, args)
            execute(*args)
            raise lost

        def advance():
            try:
                status = manager().step(quiet_seconds=0)
            except TimeoutError as error:
                if error is not lost:
                    raise
                return True
            assert status in transient, (operation, status)
            return False

        with patch.object(owner, operation, interrupted):
            wait(advance, 'lost ' + operation)
        print('Lost local reply after', operation, expected or '')

    def tmp(identity):
        return Path(f'/proc/{identity.pid}/root/tmp')

    def routed(route=proxy):
        return route.observe(manager().addresses)

    def all_routes(surge):
        return all(routed(p) == dict(left='enabled', right='enabled', surge=surge) for p in proxies)

    call('systemctl', 'start', *(s.unit for s in floor), *units)
    wait(lambda: all(Path(p.path).exists() for p in proxies), 'HAProxy admin sockets')
    wait(lambda: all_routes('disabled'), 'healthy floor')
    assert len({call('systemctl', 'show', '-p', 'MainPID', '--value', u) for u in units}) == 3
    manager().initialize()
    until('floor')
    baseline = [s.inspect()[0] for s in floor]
    assert probe('start', 9) == 'admitted'
    until('floor')
    assert probe('start', 10) == 'admitted'
    wait(lambda: journal().endswith('9|0|1|f\n10|0|1|f'), 'two concurrent baseline captures')
    assert all(not s.inspect()[1]['quiescent'] for s in floor)
    lose(slot, 'start')
    until('identified', 'waiting-unit')
    assert all_routes('disabled')
    identity, status = slot.inspect()
    assert status['quiescent']
    lose(proxy, 'expose', expected=(True,))
    assert routed(second)['surge'] == routed(third)['surge'] == 'disabled'
    lose(second, 'expose', expected=(True,))
    lose(third, 'expose', expected=(True,))
    wait(lambda: all_routes('enabled'), 'third listener routable everywhere')
    until('serving')
    # HAProxy chooses the connection, not the test. Prove it actually sent an
    # invocation to the surge process, regardless of round-robin phase.
    for n in range(11, 14):
        assert probe('start', n) == 'admitted'
        wait(lambda: journal().endswith(f'{n}|0|1|f'), 'open report')
        if not slot.inspect()[1]['quiescent']:
            break
    assert slot.inspect()[1]['activeAttempts'] == [dict(invocation=str(n), attempt='0')]
    before = probe('read', n)
    assert before.startswith('open:') and tmp(identity).joinpath('launches').read_text() == '/tmp/local.nix\n'
    print('HAProxy 2 -> 3: both baseline services and identified surge produced open reports; surge run', n)
    for original in baseline:
        tmp(original).joinpath('released').touch()
    wait(lambda: all(s.inspect()[1]['quiescent'] for s in floor), 'idle baseline peers')
    assert manager().step() == 'cooling'
    until('withdrawing')
    # Restart the owner and temporarily lose a route. It must wait, not
    # interpret TCP loss as either peer readiness or retirement evidence.
    assert not proxy.query('set server listeners/left state maint')
    until('waiting-floor')
    assert routed()['surge'] == 'enabled' and not slot.inspect()[1]['draining']
    assert not proxy.query('set server listeners/left state ready')
    lose(proxy, 'expose', 'waiting-floor', expected=(False,))
    assert routed()['surge'] == 'disabled' and routed(second)['surge'] == routed(third)['surge'] == 'enabled'
    # The first change succeeded. Loss of another admin endpoint must not
    # authorize fencing while a third proxy still advertises this listener.
    call('systemctl', 'stop', units[1])
    until('waiting-route')
    assert routed(third)['surge'] == 'enabled' and not slot.inspect()[1]['draining']
    assert probe('read', n, 20066) == before
    call('systemctl', 'start', units[1])
    wait(lambda: Path(second.path).exists(), 'second proxy did not return')
    lose(third, 'expose', 'waiting-floor', 'waiting-route', expected=(False,))
    assert all_routes('disabled') and not slot.inspect()[1]['draining']
    print('HAProxy: three routes withdrawn after partial replies and proxy loss; no premature drain')
    lose(slot, 'fence', expected=(identity,))
    until('draining')
    assert probe('start', n+1, slot.port) == 'unavailable'
    assert probe('start', n+1, 20065) == 'admitted'
    wait(lambda: journal().endswith(f'{n+1}|0|1|t'), 'floor accepted work during drain')
    assert slot.inspect()[0] == identity
    tmp(identity).joinpath('released').touch()
    until('confirmed', 'draining')
    # A previously withdrawn route must be checked even after the receipt.
    third.expose(True)
    wait(lambda: routed(third)['surge'] == 'enabled', 'route change after drain')
    lose(third, 'expose', expected=(False,))
    assert slot.inspect()[0] == identity and all_routes('disabled')
    lose(slot, 'remove')
    until('retired', 'waiting-unit')
    until('floor')
    assert [s.inspect()[0] for s in floor] == baseline
    assert not Path(f'/proc/{identity.pid}').exists() and all_routes('disabled')
    assert probe('start', n) == 'existing'
    for port in (20060, 20065, 20066):
        assert probe('read', n, port) == before.replace('open:', 'sealed:')
    assert journal() == '\n'.join(f'{i}|0|1|t' for i in range(1, n+2))
    assert sum(len(tmp(i).joinpath('launches').read_text().splitlines()) for i in baseline) == n - 8
    print('HAProxy 3 -> 2: withdrawal paused for lost peer, busy capture survived, exit confirmed, replay exact')
