"""Crash, routing and identity controls for the candidate-only service pool."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from listener_pool import Routes, ServicePool
from listener_service import Identity, LocalSurge
from test_pool import AUTH, report


class LocalPool(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.state = Path(work.name) / 'pool.json'
        self.services = []
        self.identities = []
        for i in range(3):
            role = 'surge' if i == 2 else 'floor'
            unit = f'hydra-evaluator-{role}-{i}.service'
            addr = f'127.0.0.1:{20062+i}'
            svc = Mock(role=role, address=addr, unit=unit, authority=AUTH, epoch=0, binding=b'config', executable='worker')
            status = report(i, producers=1)
            identity = Identity(f'{i:032x}', 101+i, unit, addr, AUTH, 0, status['listenerInstance'])
            svc.inspect.return_value = (identity, status)
            self.services.append(svc)
            self.identities.append(identity)
        self.slot = self.services[-1]
        self.slot.state.return_value = 'inactive'
        self.proxy = Mock(path='/run/left.sock')
        self.routes = [self.proxy]
        self.proxy.observe.return_value = dict(left='enabled', right='enabled', surge='disabled')
        self.manager().initialize()

    def manager(self):
        return ServicePool(self.services[:2], self.slot, self.routes, self.state)

    def test_unknown_start_cannot_reissue(self):
        self.slot.start.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.manager().step()
        with self.assertRaisesRegex(ValueError, 'ambiguous service state'):
            self.manager().step()
        self.slot.start.assert_called_once()
        self.proxy.expose.assert_not_called()

    def test_floor_is_not_a_surge_unit(self):
        with self.assertRaisesRegex(ValueError, 'wrong listener role'):
            LocalSurge(self.services[0].unit, 20062, 'no-config', 'worker')

    def test_restart_cannot_transfer_intent_or_receipt(self):
        old = self.identities[-1]
        self.slot.state.return_value = 'active'
        for phase, proof in [('online', None), ('withdrawing', None), ('confirmed', report(2, True)['drainReceipt'])]:
            for changed in [replace(old, invocation='7' * 32), replace(old, pid=444),
                            replace(old, instance=report(4)['listenerInstance'])]:
                self.manager().save(phase, vars(old), proof)
                self.slot.inspect.return_value = (changed, report(4))
                with self.assertRaisesRegex(ValueError, 'changed surge process'):
                    self.manager().step(0)
        self.slot.fence.assert_not_called()
        self.slot.remove.assert_not_called()
        self.proxy.expose.assert_not_called()

    def test_disabled_proxy_after_restart_must_not_readmit(self):
        old = self.identities[-1]
        self.slot.state.return_value = 'active'
        self.manager().save('withdrawing', vars(old))
        self.slot.inspect.return_value = (old, report(2, True, pending=1))
        self.assertEqual(self.manager().step(), 'draining')
        self.slot.inspect.return_value = (old, report(2, True))
        self.assertEqual(self.manager().step(), 'confirmed')
        self.proxy.observe.return_value.update(left='unavailable')
        self.assertEqual(self.manager().step(), 'waiting-floor')
        self.proxy.expose.assert_not_called()
        self.slot.remove.assert_not_called()

    def test_lost_withdrawal_reply_is_not_an_invitation_to_reenable(self):
        identity = self.identities[-1]
        self.slot.state.return_value = 'active'
        self.manager().save('withdrawing', vars(identity))
        routes = self.proxy.observe.return_value
        routes['surge'] = 'enabled'

        def disable(enabled):
            self.assertIs(enabled, False)
            routes['surge'] = 'disabled'
            raise TimeoutError('lost reply')

        self.proxy.expose.side_effect = disable
        with self.assertRaisesRegex(TimeoutError, 'lost reply'):
            self.manager().step()
        self.slot.fence.assert_not_called()
        self.assertEqual(self.manager().step(), 'fenced')
        self.slot.fence.assert_called_once_with(identity)
        self.proxy.expose.assert_called_once_with(False)
        self.slot.remove.assert_not_called()

    def test_route_inventory_bound_in_record(self):
        self.routes.append(self.proxy)
        with self.assertRaisesRegex(ValueError, 'ambiguous proxy set'):
            self.manager()
        self.routes[1] = Mock(path='/run/right.sock')
        with self.assertRaisesRegex(ValueError, 'wrong service pool record'):
            self.manager().step()
        self.manager().save('cold')
        self.routes.pop()
        with self.assertRaisesRegex(ValueError, 'wrong service pool record'):
            self.manager().step()
        self.slot.start.assert_not_called()

    def test_withdraw_every_route_before_fence_and_recheck_before_exit(self):
        old = self.identities[-1]
        self.slot.state.return_value = 'active'
        peer = Mock(path='/run/right.sock')
        self.routes.append(peer)
        self.manager().save('withdrawing', vars(old))
        peer.observe.side_effect = ConnectionRefusedError()
        self.assertEqual(self.manager().step(), 'waiting-route')
        peer.observe.side_effect = None
        peer.observe.return_value = dict(left='enabled', right='enabled', surge='enabled')
        self.assertEqual(self.manager().step(), 'disabling')
        peer.expose.assert_called_once_with(False)
        self.slot.fence.assert_not_called()
        peer.observe.return_value.update(surge='disabled')
        self.assertEqual(self.manager().step(), 'fenced')
        self.slot.inspect.return_value = (old, report(2, True))
        self.assertEqual(self.manager().step(), 'confirmed')
        self.proxy.observe.return_value.update(surge='unavailable')
        self.assertEqual(self.manager().step(), 'disabling')
        peer.observe.side_effect = TimeoutError()
        self.assertEqual(self.manager().step(), 'waiting-route')
        self.slot.remove.assert_not_called()
        self.proxy.observe.return_value.update(surge='disabled')
        peer.observe.side_effect = None
        self.assertEqual(self.manager().step(), 'stopping')
        self.slot.remove.assert_called_once_with(old, report(2, True)['drainReceipt'])

    def test_second_local_manager_cannot_cross_mutation(self):
        def overlapping():
            with self.assertRaises(BlockingIOError):
                self.manager().step()
        self.slot.start.side_effect = overlapping
        self.assertEqual(self.manager().step(), 'starting')
        self.slot.start.assert_called_once()
        with self.assertRaisesRegex(ValueError, 'ambiguous service state'):
            self.manager().step()

    def test_wrong_backend_address_or_duplicate_row(self):
        routes = Routes('/unused')
        header = '# pxname,svname,type,addr,status,weight,check_status\n'
        rows = ('listeners,FRONTEND,0,,OPEN,,\nlisteners,BACKEND,1,,UP,1,\n'
                'listeners,surge,2,127.0.0.1:20064,MAINT,1,\n')
        routes.query = Mock(return_value=header + rows)
        with self.assertRaisesRegex(ValueError, 'wrong evaluator backend'):
            routes.observe({'surge': '127.0.0.1:20062'})
        routes.query.return_value += rows
        with self.assertRaisesRegex(ValueError, 'unexpected evaluator proxy'):
            routes.observe({'surge': '127.0.0.1:20064'})


if __name__ == '__main__':
    unittest.main()
