"""Synthetic candidate inspections: a restart, a stopped peer and a serving peer."""
import unittest
from copy import deepcopy
from unittest.mock import patch

from activation_evidence import confirm, pending, preflight
from host_identity import capture

OLD, NEW, COLD, HOT = (c * 32 for c in 'abcd')
FLEET = {'pool': 'warm', 'history': 'ledger', 'wireHistory': 'wire', 'scope': 'scope'}
TOKEN = 'act-19-2-' + '1' * 64


def substitute(value):
    # Include Python-equal, JSON-distinct substitutions.
    if type(value) is bool:
        return int(value)
    if type(value) is int:
        return float(value)
    return 'different'


class ActivationEvidence(unittest.TestCase):
    def setUp(self):
        inventory = {'region': 'us-east-2', 'hosts': {}, 'endpoints': {'workers': {}}}
        policy = dict(FLEET, allowDrain=True, allowReopen=False, workerActivationBarrier=True,
                      claimants=['19', '20', '21'], members=[])
        model = dict(FLEET, claimant='19', claimants=policy['claimants'][:], host='0.0.0.0', port=20070)
        self.report = dict(FLEET, mode='inspect', status='ok', workerActivationBarrier=True,
                           epoch=10, pulse=3, demand={'pending': 2}, members=[])
        self.slots, self.routes = {}, []
        for i, (name, actor, running) in enumerate([('127.0.0.2', OLD, False), ('worker2', COLD, False),
                                                    ('127.0.0.3', HOT, True)]):
            who, port = policy['claimants'][i], 20070 + i
            inventory['hosts'][name] = {'instance_id': 'i-' + str(i) * 17, 'role': 'worker', 'slot': who}
            inventory['endpoints']['workers'][who] = {'host': name, 'port': port}
            policy['members'].append({'host': name, 'port': port, 'claimant': who, 'drainRequested': False})
            self.slots[name] = {'actor': actor, 'running': running, 'revision': 1}
            revision, stored = (2, NEW) if i == 0 else (1, actor)
            self.routes.append([who, str(revision), stored, name, port, False])
            admitted = None if i == 1 else stored
            token = [TOKEN, None, 'act-21-1-' + '2' * 64][i]
            binding = None if i == 1 else dict(FLEET, claimant=who, actor=stored, host=name, port=port,
                                               directoryRevision=revision, generation=1, activationToken=token)
            reasons = [[{'kind': 'activationPending'}], [{'kind': 'routeUnreachable'}, {'kind': 'gateClosed'}], []]
            self.report['members'].append({
                'host': name, 'port': port, 'claimant': who, 'drainRequested': False, 'expectedWorker': None,
                'admitted': admitted, 'live': admitted, 'routeReachable': i != 1, 'held': False, 'generation': 1,
                'action': 'waitClosed' if i == 1 else 'keepServing', 'directoryMatches': i != 1,
                'directoryWorker': stored, 'directoryRevision': revision, 'directoryHost': name, 'directoryPort': port,
                'directoryDraining': False, 'activated': running, 'activationRequired': True, 'activationToken': token,
                'activationBinding': binding, 'readyForLaunch': running, 'blockingReasons': reasons[i]})
        self.target, self.cold, self.hot = self.report['members']
        self.inputs = [inventory, '127.0.0.2', model, '123456789012', NEW, self.report, policy, self.slots, self.routes]
        self.reply = dict(FLEET, status='activated', outcomeClass='activated', replayed=False,
                          claimant='19', host='127.0.0.2', port=20070, actor=NEW, activatedGeneration=1,
                          currentGeneration=1, directoryRevision=2, activationToken=TOKEN)

    def activate(self):
        evidence = pending(*self.inputs)
        self.target.update(activated=True, readyForLaunch=True, blockingReasons=[])
        return [evidence, self.report, *self.inputs[6:], self.reply]

    def reject_changes(self, check, inputs, obj, *, skip=()):
        for key, value in obj.copy().items():
            if key in skip:
                continue
            with self.subTest(field=key), patch.dict(obj, {key: substitute(value)}), self.assertRaises(ValueError):
                check(*inputs)

    def test_complete_snapshot_and_legacy_refusal(self):
        with self.assertRaisesRegex(ValueError, 'peer directory route'):
            capture(*self.inputs[:6])
        expected = {'account': '123456789012', 'region': 'us-east-2', 'instanceId': 'i-' + '0' * 17,
                    'invocation': NEW, 'claimant': '19', 'admission': deepcopy(self.report)}
        args = self.activate()
        self.assertEqual(args[0], expected)
        self.assertIsNone(confirm(*args))

    def test_pending_substitutions(self):
        # worker.json host is the local bind address, not the inspected endpoint.
        self.reject_changes(pending, self.inputs, self.inputs[2], skip=('host',))
        for obj in [self.target, self.cold, self.hot, self.target['activationBinding'], self.hot['activationBinding'],
                    *self.slots.values(), self.inputs[6]]:
            self.reject_changes(pending, self.inputs, obj)
        for obj, change in [(self.target, {'readyForLaunch': True}), (self.target, {'held': True}),
                            (self.target, {'action': 'advertise'}), (self.hot, {'activated': False}),
                            (self.target, {'blockingReasons': [{'kind': 'activationPending'}, {'kind': 'slotHeld'}]}),
                            (self.cold, {'directoryHost': '127.0.0.2'}), (self.cold, {'directoryWorker': NEW}),
                            (self.cold, {'routeReachable': True}), (self.cold, {'directoryMatches': True}),
                            (self.report, {'workerActivationBarrier': 1}), (self.report, {'mode': 'reconcile'}),
                            (self.report, {'members': [self.target, self.cold, self.cold]}),
                            (self.target['activationBinding'], {'extra': True}),
                            (self.inputs[6], {'allowReopen': True}),
                            (self.inputs[6]['members'][1], {'expectedWorker': None}),
                            (self.slots['127.0.0.2'], {'running': True})]:
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(ValueError):
                pending(*self.inputs)
        for index, value in [(3, 'bad'), (4, OLD), (4, COLD), (4, HOT), (4, 'bad'), (5, {}), (7, None)]:
            args = self.inputs.copy()
            args[index] = value
            with self.subTest(index=index), self.assertRaises(ValueError):
                pending(*args)

    def test_cold_peer_requires_independent_and_exclusive_identity(self):
        with patch.dict(self.cold), self.assertRaises(ValueError):
            del self.cold['directoryHost']
            pending(*self.inputs)
        self.cold['directoryWorker'] = self.routes[1][2] = self.slots['worker2']['actor'] = NEW
        with self.assertRaises(ValueError):
            pending(*self.inputs)

    def test_missing_pin_does_not_expose_evidence(self):
        self.inputs[6]['members'][1]['host'] = TOKEN
        with self.assertRaises(ValueError) as error:
            pending(*self.inputs)
        self.assertNotIn(TOKEN, str(error.exception))

    def test_every_capacity_route_and_pin(self):
        for i, route in enumerate(self.routes):
            for j, value in enumerate(route):
                routes = deepcopy(self.routes)
                routes[i][j] = substitute(value)
                with self.subTest(i=i, j=j), self.assertRaises(ValueError):
                    pending(*self.inputs[:-1], routes)
            pin = self.inputs[0]['endpoints']['workers'][route[0]]
            with patch.dict(pin, port=20074), self.assertRaises(ValueError):
                pending(*self.inputs)
        for routes in [self.routes[:-1], self.routes * 2, [self.routes[0]] * 3]:
            with self.assertRaises(ValueError):
                pending(*self.inputs[:-1], routes)

    def test_grant_race_and_lost_reply(self):
        self.hot.update(action='keepHeld', held=True, readyForLaunch=False,
                        blockingReasons=[{'kind': 'slotHeld', 'generation': 1}])
        args = self.activate()
        self.target.update(action='keepHeld', held=True, readyForLaunch=False,
                           blockingReasons=[{'kind': 'slotHeld', 'generation': 2}], generation=2)
        with self.assertRaises(ValueError):  # stale nested generation
            confirm(*args)
        self.target['activationBinding']['generation'] = 2
        confirm(*args)  # immediate demand after fresh activation
        self.reply.update(currentGeneration=2, replayed=True)
        confirm(*args)  # lost reply after dispatch
        for change in [{'replayed': False}, {'activatedGeneration': 2}, {'currentGeneration': 3}]:
            with patch.dict(self.reply, change), self.assertRaises(ValueError):
                confirm(*args)

    def test_reply_and_readback_substitutions(self):
        args = self.activate()
        saved = args[0]['admission']['members'][0]
        for obj in [self.reply, self.target, self.target['activationBinding'], self.cold, self.hot, saved]:
            self.reject_changes(confirm, args, obj)
        for change in [{'extra': True}, {'currentGeneration': 0, 'replayed': True}, {'status': 'registered'}]:
            with patch.dict(self.reply, change), self.assertRaises(ValueError):
                confirm(*args)
        with self.assertRaises(ValueError):
            confirm(*args[:-2], self.routes[:-1], self.reply)

    def test_cold_peer_instance_reuse(self):
        hosts = self.inputs[0]['hosts']
        hosts['worker2']['instance_id'] = hosts[self.inputs[1]]['instance_id']
        with self.assertRaisesRegex(ValueError, 'ambiguous worker instances'):
            pending(*self.inputs)

    def test_preflight_checks_every_opening(self):
        proof = pending(*self.inputs)
        for active in (False, True):
            self.target.update(activated=active, readyForLaunch=active,
                               blockingReasons=[] if active else [{'kind': 'activationPending'}])
            self.assertIs(preflight(proof, self.report, *self.inputs[6:]), self.target)
            for row in (self.target, self.hot):
                with self.subTest(active=active, claimant=row['claimant']), patch.dict(row, activationToken='new'), \
                        patch.dict(row['activationBinding'], activationToken='new'), self.assertRaisesRegex(
                            ValueError, 'changed opening'):
                    preflight(proof, self.report, *self.inputs[6:])

    def test_reopen_same_actor_same_generation(self):
        self.target['generation'] = self.target['activationBinding']['generation'] = 0
        self.reply.update(activatedGeneration=0, currentGeneration=0)
        args = self.activate()
        self.reply['replayed'] = True
        confirm(*args)
        for row in (self.target, self.hot):
            changed = {'activationToken': 'new-opening'}
            with patch.dict(row, changed), patch.dict(row['activationBinding'], changed):
                with self.assertRaises(ValueError):
                    confirm(*args)
                with patch.dict(self.reply, changed), self.assertRaises(ValueError):
                    confirm(*args)


if __name__ == '__main__':
    unittest.main()
