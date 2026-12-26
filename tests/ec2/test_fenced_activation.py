"""Recover an uncertain activation from the controller's own archived opening."""
import hashlib
import unittest
from copy import deepcopy
from unittest.mock import Mock, call, patch

import test_activation_evidence as fixture
from coordination import GATE, OWNER
from distributed import Capacity
from fenced_activation import readmit
from psycopg2.extensions import TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS
from static_operator import canonical, decode


class FencedActivation(unittest.TestCase):
    def setUp(self):
        self.f = fixture.ActivationEvidence()
        self.f.setUp()
        inventory, self.name, self.model, account, actor, report, policy, slots, routes = self.f.inputs
        slots[self.name]['stopped_boot'] = 'old'
        self.io = io = Mock(managed=True, inventory=dict(inventory, warm_workers=1), owner=account,
                            pins=[], control='controller')
        io.checked.return_value = policy
        io.operator.inspect.side_effect = lambda control: deepcopy(report)
        io.demand.return_value = {'pending': 2, 'charged': 0, 'routes': routes}
        io.instance.return_value = 'running'
        io.connected.return_value = True
        io.boot_id.return_value = 'new'
        io.operator.actor.return_value = actor
        io.operator.worker_context.return_value = (account, self.model, None)
        io.run.side_effect = self.transport
        self.binding = deepcopy(self.f.target['activationBinding'])
        self.activate = Mock(side_effect=TimeoutError)

        self.journal = Mock(io=io, save=Mock(side_effect=self.save))
        self.journal.load.side_effect = lambda: deepcopy(self.state)
        self.cursor = self.journal.cursor
        self.status = Mock(return_value=TRANSACTION_STATUS_IDLE)
        self.cursor.connection = Mock(autocommit=True, get_transaction_status=self.status)
        self.cursor.execute.side_effect = self.execute
        self.locks = Mock(return_value=2)
        self.archive = None
        ctrl = Capacity(io, self.journal)
        ctrl.slots = slots
        ctrl.save({'worker': self.name, 'phase': 'admitting', 'actor': actor, 'boot': 'new', 'generation': 1})
        with self.assertRaises(TimeoutError):
            readmit(io, self.journal)
        self.activate.assert_called_once_with(self.binding)
        self.activate = Mock(return_value=self.f.reply)
        self.journal.save.reset_mock()

    def save(self, state, *, initial):
        self.state = deepcopy(state)

    def execute(self, sql, params):
        if 'pg_locks' in sql:
            self.assertEqual(params, (OWNER, GATE))
            row = ('on', 'on', self.locks())
        elif sql.startswith('INSERT INTO fleet_capacity.openings'):
            self.assertIsNone(self.archive)
            self.assertEqual(params[0], fixture.NEW)
            self.archive = decode(params[1])
            return
        else:
            self.assertIn('FROM fleet_capacity.openings', sql)
            self.assertEqual(params, (fixture.NEW,))
            row = (canonical(self.archive),) if self.archive else None
        self.cursor.fetchone.return_value = row

    def transport(self, host, command, payload=None):
        if host == self.name:
            self.assertEqual(command, 'cat /run/hydra-fleet/worker.json')
            return canonical(self.model)
        self.assertEqual(host, self.io.control)
        self.assertIn('activate-managed-host-group', command)
        self.assertNotIn(fixture.TOKEN, command)
        self.assertEqual(self.archive['proof']['invocation'], fixture.NEW)
        marker = hashlib.sha256(canonical(self.archive).encode()).hexdigest()
        self.assertEqual(self.state['change']['opening'], marker)
        return canonical(self.activate(payload))

    def refused(self, reason, *, attempted=False, error=ValueError):
        with self.assertRaisesRegex(error, reason):
            readmit(self.io, self.journal)
        self.assertEqual(self.activate.call_args_list, [call(self.binding)] if attempted else [])
        self.journal.save.assert_not_called()
        self.io.operator.apply.assert_not_called()
        self.assertEqual(self.state['change']['phase'], 'admitting')

    def lost_registration(self):
        self.archive = None
        del self.state['change']['opening']

    def test_grant_before_archive_after_lost_registration(self):
        self.lost_registration()
        self.f.target['generation'] = self.f.target['activationBinding']['generation'] = 2
        self.refused('registration generation')
        self.assertIsNone(self.archive)

    def test_missing_or_invalid_registration_generation(self):
        self.lost_registration()
        intent = self.state['change']
        for value in (None, False, True, 1.0, -1, 2**63):
            with self.subTest(value=value), patch.dict(intent, generation=value):
                self.refused('registration generation')
        del intent['generation']
        self.refused('registration generation')
        self.assertIsNone(self.archive)

    def test_changed_registration_generation_after_activation(self):
        self.f.activate()
        self.f.target['generation'] = self.f.target['activationBinding']['generation'] = 2
        self.f.reply.update(currentGeneration=2, replayed=True)
        self.state['change']['generation'] = 2
        self.refused('foreign worker opening')

    def test_inconsistent_charges_before_archive(self):
        self.lost_registration()
        view = self.io.demand.return_value
        self.io.demand.side_effect = [view] + [dict(view, charged=1)] * 3
        self.refused('inconsistent charge observation', error=SystemExit)
        self.assertIsNone(self.archive)

    def test_inconsistent_charges_before_activation(self):
        view = self.io.demand.return_value
        self.io.demand.side_effect = [view] + [dict(view, charged=1)] * 3
        self.refused('inconsistent charge observation', error=SystemExit)

    def test_inconsistent_charges_before_checkpoint(self):
        self.f.activate()
        self.f.reply.update(replayed=True)
        view = self.io.demand.return_value
        self.io.demand.side_effect = [view, view] + [dict(view, charged=1)] * 3
        self.refused('inconsistent charge observation', attempted=True, error=SystemExit)

    def test_invalid_archived_charge_without_activation_intent(self):
        # After an archive-only crash, the digest is not yet in the journal.
        del self.state['change']['opening']
        for value in (False, 0.0, 1, -1, None):
            with self.subTest(value=value), patch.dict(self.archive, charged=value):
                self.refused('invalid retained admission')
        del self.archive['charged']
        self.refused('invalid retained admission')

    def test_malformed_observer_count_is_not_a_transient_mismatch(self):
        view = self.io.demand.return_value
        for key in ('pending', 'charged'):
            for value in (False, 0.0, -1, None):
                with self.subTest(key=key, value=value):
                    self.io.demand.side_effect = [view, {**view, key: value}]
                    self.refused('invalid capacity observation')

    def test_held_peer_at_archival_and_target_grant_during_activation(self):
        self.lost_registration()
        self.f.hot.update(held=True, action='keepHeld', readyForLaunch=False,
                          blockingReasons=[{'kind': 'slotHeld', 'generation': 1}])
        view = self.io.demand.return_value
        view['charged'] = 1

        def grant(binding):
            self.assertEqual(binding, self.binding)
            self.assertEqual(self.archive['charged'], 1)
            self.f.activate()
            self.f.target.update(generation=2, held=True, action='keepHeld', readyForLaunch=False,
                                 blockingReasons=[{'kind': 'slotHeld', 'generation': 2}])
            self.f.target['activationBinding']['generation'] = 2
            view['charged'] = 2
            return self.f.reply

        self.activate.side_effect = grant
        readmit(self.io, self.journal)
        self.activate.assert_called_once_with(self.binding)
        self.assertEqual(self.archive['charged'], 1)
        self.assertIsNone(self.state['change'])
        self.io.operator.apply.assert_called_once_with('checkpoint', renderer=self.io.control)

    def test_transient_charge_mismatch_repeats_only_reads(self):
        self.f.activate()
        self.f.reply.update(replayed=True)
        view = self.io.demand.return_value
        self.io.demand.reset_mock()
        self.io.demand.side_effect = [view, dict(view, charged=1), view, dict(view, charged=1), view]
        readmit(self.io, self.journal)
        self.assertEqual(self.io.demand.call_count, 5)
        self.activate.assert_called_once_with(self.binding)
        self.io.operator.apply.assert_called_once_with('checkpoint', renderer=self.io.control)
        self.journal.save.assert_called_once()

    def test_reopened_peer_or_target_same_actor_revision_and_generation(self):
        for row in (self.f.hot, self.f.target):
            with self.subTest(claimant=row['claimant']), patch.dict(row, activationToken='reopened'), \
                    patch.dict(row['activationBinding'], activationToken='reopened'):
                self.refused('changed opening')

    def test_reopened_peer_with_new_actor(self):
        actor = self.f.routes[2][2] = 'e' * 32
        self.f.hot.update(admitted=actor, live=actor, directoryWorker=actor, activationToken='reopened')
        self.f.hot['activationBinding'].update(actor=actor, activationToken='reopened')
        self.refused('changed directory', error=SystemExit)

    def test_changed_stored_route_of_cold_peer(self):
        self.f.cold['directoryHost'] = self.name
        self.refused('inconsistent inspected worker')

    def test_missing_archive_not_reconstructed(self):
        self.archive = None
        self.refused('lost admission archive')
        self.assertIsNone(self.archive)

    def test_wrong_instance_in_archive(self):
        self.archive['proof']['instanceId'] = 'i-' + '9' * 17
        self.refused('invalid retained admission')

    def test_foreign_session(self):
        self.journal.io = Mock()
        self.refused('foreign capacity session')

    def test_explicit_transaction_even_with_autocommit(self):
        self.status.side_effect = [TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS]
        self.refused('open capacity transaction')

    def test_lost_election_before_rpc(self):
        self.locks.side_effect = [2, 1]
        self.refused('capacity election')

    def test_changed_owner(self):
        context = self.io.operator.worker_context
        context.side_effect = [context.return_value, ('999999999999', self.model, None)]
        self.refused('changed owner')

    def test_changed_boot(self):
        self.io.boot_id.side_effect = ['new', 'new', 'later']
        self.refused('changed instance, boot or invocation')

    def test_wrong_invocation(self):
        self.io.operator.actor.return_value = fixture.OLD
        self.refused('changed instance, boot or invocation')

    def test_active_recovery_refuses_fresh_reply(self):
        self.f.activate()
        self.refused('stale activation reply', attempted=True)

    def test_replay_after_grant_uses_original_binding(self):
        self.f.activate()
        self.f.target['generation'] = self.f.target['activationBinding']['generation'] = 2
        self.f.reply['replayed'] = True
        self.refused('stale activation reply', attempted=True)
        self.activate.reset_mock()
        self.f.reply['currentGeneration'] = 2
        result = readmit(self.io, self.journal)
        self.activate.assert_called_once_with(self.binding)
        self.io.operator.apply.assert_called_once_with('checkpoint', renderer=self.io.control)
        self.assertEqual(result, {'worker': self.name, 'phase': 'admitted', 'invocation': fixture.NEW})
        expected = self.f.slots.copy()
        expected[self.name] = {'actor': fixture.NEW, 'revision': 2, 'running': True}
        self.journal.save.assert_called_once()
        self.assertEqual(self.state['slots'], expected)
        self.assertIsNone(self.state['change'])
