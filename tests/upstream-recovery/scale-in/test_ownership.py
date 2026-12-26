"""Offline boundaries of the single-owner ServicePool, not distributed acceptance.

Separate state directories model unsupported cross-host use. One shared fake
route suffices to disprove exclusion, not to prove any traffic was admitted.
The counterexamples assert the gap; replace them with refusal tests when the
actuators can fence outstanding writes and retain exact exit evidence.
"""
import json
import select
import signal
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch, sentinel

from listener_pool import ServicePool
from listener_service import Identity, LocalSurge
from test_pool import AUTH, report


def listener(role, i):
    unit = f'hydra-evaluator-{role}-{i}.service'
    address = f'127.0.0.1:{20062+i}'
    service = Mock(role=role, address=address, unit=unit, authority=AUTH, epoch=0,
                   binding=b'config', executable='worker')
    status = report(i)
    identity = Identity(f'{i:032x}', 101+i, unit, address, AUTH, 0, status['listenerInstance'])
    service.inspect.return_value = identity, status
    return service


class Ownership(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.floor = [listener('floor', i) for i in range(2)]
        self.slot = listener('surge', 2)
        self.identity = self.slot.inspect.return_value[0]
        self.slot.state.return_value = 'active'
        self.route = 'disabled'
        self.trace = []
        self.slot.fence.side_effect = lambda identity: self.trace.append(('fence', self.route))
        self.slot.remove.side_effect = lambda identity, proof: self.trace.append(('remove', self.route))
        self.owner = self.pool(self.root / 'pool.json')
        # Identified, not yet exposed. No real start, socket or process.
        self.owner.save('online', vars(self.identity), initial=True)

    def tearDown(self):
        # Every scenario starts identified. None may issue a fresh activation.
        self.slot.start.assert_not_called()

    def pool(self, path, expose=None):
        proxy = Mock(path=str(self.root / 'proxy.sock'), observe=self.observe, expose=expose or self.expose)
        return ServicePool(self.floor, self.slot, [proxy], path)

    def observe(self, addresses):
        self.trace.append(('observe', self.route))
        return {'left': 'enabled', 'right': 'enabled', 'surge': self.route}

    def expose(self, enable):
        self.route = 'enabled' if enable else 'disabled'
        self.trace.append(('expose', self.route))

    @contextmanager
    def paused_enable(self, *, shared):
        entered, release = Event(), Event()

        def delayed(enable):
            self.assertIs(enable, True)
            entered.set()
            self.assertTrue(release.wait(5), 'stalled enable was not released')
            self.expose(enable)

        path = self.owner.path
        if not shared:
            # Same online checkpoint and same resources, different lock domain.
            path = self.root / 'other' / 'pool.json'
            path.parent.mkdir(mode=0o700)
            self.pool(path).save('online', vars(self.identity), initial=True)
            self.assertEqual(path.read_bytes(), self.owner.path.read_bytes())
        with ThreadPoolExecutor(1) as worker:
            step = worker.submit(self.pool(path, delayed).step)

            def resume():
                release.set()
                self.assertEqual(step.result(timeout=5), 'enabling')

            try:
                self.assertTrue(entered.wait(5), 'caller never reached expose(True)')
                yield resume
            finally:
                if not release.is_set():
                    resume()

    def withdraw(self):
        self.assertEqual(self.route, 'enabled')
        self.assertEqual(self.owner.step(0), 'withdrawing')
        self.assertEqual(self.owner.step(), 'disabling')
        self.assertEqual(self.route, 'disabled')

    def confirm(self):
        self.assertEqual(self.owner.step(), 'fenced')
        self.slot.fence.assert_called_once_with(self.identity)
        self.slot.inspect.return_value = self.identity, report(2, True)
        self.assertEqual(self.owner.step(), 'confirmed')

    def test_one_directory_excludes_overlap_then_withdraws(self):
        with self.paused_enable(shared=True):
            with self.assertRaises(BlockingIOError):
                self.owner.step()
            self.assertEqual(self.trace, [('observe', 'disabled')])
        self.withdraw()
        self.trace.clear()
        self.confirm()
        self.assertEqual(self.owner.step(), 'stopping')
        self.assertEqual(self.trace, [
            ('observe', 'disabled'), ('fence', 'disabled'),
            ('observe', 'disabled'),  # confirmation
            ('observe', 'disabled'), ('remove', 'disabled'),
        ])
        self.inactive_successor()
        self.slot.remove.assert_called_once_with(self.identity, report(2, True)['drainReceipt'])

    def test_enable_before_last_observation_is_withdrawn_again(self):
        with self.paused_enable(shared=False):
            self.assertEqual(self.owner.step(), 'enabling')
            self.withdraw()
            self.confirm()
        self.assertEqual(self.owner.step(), 'disabling')
        self.assertEqual(self.route, 'disabled')
        self.slot.remove.assert_not_called()

    @contextmanager
    def late_enable(self, *, confirmed):
        with self.paused_enable(shared=False) as resume:
            self.assertEqual(self.owner.step(), 'enabling')
            self.withdraw()
            if confirmed:
                self.confirm()

            def state():
                # The second caller already has its route snapshot. Let the
                # first caller finish the actual write before returning state.
                resume()
                return self.slot.state.return_value

            self.trace.clear()
            with patch.object(self.slot.state, 'side_effect', state):
                yield

    def test_independent_directories_allow_late_enable_before_fence(self):
        with self.late_enable(confirmed=False):
            self.assertEqual(self.owner.step(), 'fenced')
        self.assertEqual(self.trace, [('observe', 'disabled'), ('expose', 'enabled'), ('fence', 'enabled')])
        self.slot.fence.assert_called_once_with(self.identity)
        self.slot.remove.assert_not_called()

    def test_independent_directories_allow_late_enable_before_remove(self):
        with self.late_enable(confirmed=True):
            self.assertEqual(self.owner.step(), 'stopping')
        self.assertEqual(self.trace, [('observe', 'disabled'), ('expose', 'enabled'), ('remove', 'enabled')])
        self.slot.remove.assert_called_once_with(self.identity, report(2, True)['drainReceipt'])

    def test_inactive_successor_can_retire_with_route_reenabled(self):
        with self.late_enable(confirmed=True):
            self.slot.state.return_value = 'inactive'
            self.assertEqual(self.pool(self.owner.path).step(), 'retired')
        self.assertEqual(self.trace, [('observe', 'disabled'), ('expose', 'enabled')])
        self.assertEqual(self.route, 'enabled')
        self.assertEqual(json.loads(self.owner.path.read_bytes())['phase'], 'cold')
        with self.assertRaisesRegex(ValueError, '^unexpected cold service$'):
            self.pool(self.owner.path).step()
        self.slot.remove.assert_not_called()

    def test_active_replacement_cannot_inherit_confirmation(self):
        self.assertEqual(self.owner.step(), 'enabling')
        self.withdraw()
        self.confirm()
        checkpoint = self.owner.path.read_bytes()
        for identity, status in [
            (replace(self.identity, invocation='f' * 32), report(2, True)),
            (replace(self.identity, pid=404), report(2, True)),
            (replace(self.identity, instance=report(3)['listenerInstance']), report(3, True)),
        ]:
            with self.subTest(identity=identity):
                self.slot.inspect.return_value = identity, status
                self.trace.clear()
                with self.assertRaisesRegex(ValueError, '^changed surge process$'):
                    self.pool(self.owner.path).step()
                self.assertEqual(self.trace, [('observe', 'disabled')])
                self.assertEqual(self.owner.path.read_bytes(), checkpoint)
                self.slot.remove.assert_not_called()

    def inactive_successor(self):
        self.slot.state.return_value = 'inactive'
        self.slot.inspect.reset_mock()
        self.assertEqual(self.pool(self.owner.path).step(), 'retired')
        self.slot.inspect.assert_not_called()
        self.assertEqual(self.pool(self.owner.path).step(), 'floor')

    def test_inactive_retires_even_if_owner_was_lost_before_remove(self):
        self.assertEqual(self.owner.step(), 'enabling')
        self.withdraw()
        self.confirm()
        self.inactive_successor()
        self.slot.remove.assert_not_called()

    def test_inactive_retires_even_after_failed_exit_observation(self):
        self.assertEqual(self.owner.step(), 'enabling')
        self.withdraw()
        self.confirm()
        checkpoint = self.owner.path.read_bytes()
        # Use the real removal checks with no usable descriptor or live signal.
        self.slot.pinned.return_value = nullcontext(sentinel.pidfd)
        self.slot.control.return_value = report(2, True)
        self.slot.supervisor.return_value = self.identity.pid, self.identity.invocation
        self.slot.remove.side_effect = partial(LocalSurge.remove, self.slot)
        signals = self.enterContext(patch('listener_service.signal', SIGTERM=signal.SIGTERM))
        polling = self.enterContext(patch('listener_service.select', POLLIN=select.POLLIN))
        exited = polling.poll.return_value
        exited.poll.return_value = []
        with self.assertRaisesRegex(ValueError, '^no exit observation; do not escalate$'):
            self.owner.step()
        self.slot.pinned.assert_called_once_with(self.identity)
        self.slot.control.assert_called_once_with(self.identity.instance)
        self.slot.supervisor.assert_called_once_with()
        exited.register.assert_called_once_with(sentinel.pidfd, select.POLLIN)
        signals.pidfd_send_signal.assert_called_once_with(sentinel.pidfd, signal.SIGTERM)
        exited.poll.assert_called_once_with(10000)
        self.assertEqual(self.owner.path.read_bytes(), checkpoint)
        self.inactive_successor()
        self.slot.remove.assert_called_once_with(self.identity, report(2, True)['drainReceipt'])


if __name__ == '__main__':
    unittest.main()
