"""Fault injection at the fleet operator's DB, storage and transport boundaries."""
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import static_operator as op


STAGES = ['journal-a', 'journal-b', 'setup-a', 'setup-b']
LEDGERS = ('managed', 'ledger_a', 'ledger_b')
DELIVERY = (*LEDGERS, 'journal_a', 'journal_b', 'source_a', 'source_b')
DATABASES = ('managed', 'source_a', 'source_b', 'ledger_a', 'ledger_b', 'journal_a', 'journal_b')
PSQL = ['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-U']
JOURNAL_MISMATCH = 'sealed journal .* differ: b'
WORKLOAD = dict(version=1, project='catalog', selection=dict(name=['release', 'artifact'], output='out'),
                jobs=dict(a=dict(label='manual', cpu=2, name='catalog-manual'),
                          b=dict(label='index', cpu=3, name='catalog-index')),
                inputs={lane: '/nix/store/' + lane * 32 + '-site-' + lane + '.nix' for lane in 'ab'},
                directory='/nix/store/' + 'c' * 32 + '-hydra-fleet-jobs')


def private_file(path, text):
    path.touch(mode=0o600)
    path.write_text(text)
    return path


class FakeRoles:
    inventory = {'hosts': {
        'c1': {'role': 'control'}, 'c2': {'role': 'control'},
        'ea': {'role': 'evaluator', 'lane': 'a'}, 'eb': {'role': 'evaluator', 'lane': 'b'},
        'w1': {'role': 'worker'}, 'w2': {'role': 'worker'},
    }}
    fixture = False
    owner_scopes = None
    pins = [["c1", "ssh-ed25519", "control1"]]

    def __init__(self, record, state):
        self.record = record
        self.state = state
        self.owner = '123456789012'
        self.calls = []
        self.alive = []
        self.issued = []
        self.probes = {}
        self.interrupted = self.wrong_scope = None
        self.models = {host: {name + '-schedule.json': {'interval': interval, 'lanes': ['a', 'b']}
                              for name in ('shared', 'lane-a', 'lane-b')}
                       for host, interval in [('c1', 1000), ('c2', 2000)]}
        self.saved = {}
        self.lost = None
        self.diverged = False
        self.fresh = True
        self.receipt = None
        self.scopes = [dict(lane=k, scope=k * 2) for k in 'ab']
        self.lose_roster = True
        self.balances = {db: {'unfinished': 0, 'held': 0, 'unpaired': 0} for db in LEDGERS}
        self.delivery = {db: {'format': 7, 'invalid': 0, 'tokens': []} for db in DELIVERY}
        self.facts = op.empty_progress()

    def describe(self, name):
        self.calls.append((name, 'describe'))

    def recipients(self, action, *, before=None):
        return [host for host, cmd in self.calls[:before] if cmd == action]

    def observe(self, phase='live'):
        if phase == 'fresh' and not self.fresh:
            raise SystemExit('already provisioned')
        if phase in STAGES:
            if self.issued[-1] != phase:
                raise SystemExit('unexpected DB prefix')
            if phase != 'setup-b':
                return {'verified': not self.diverged}
            if self.receipt or any(self.facts.values()):
                raise SystemExit('expected unused lanes and absence of roster')
        if phase in ('roster', 'owner-roster'):
            if not self.receipt:
                raise SystemExit('incomplete roster')
            if phase == 'owner-roster' and self.owner_scopes is not None:
                return self.owner_scopes
            return self.scopes
        return {'delivery': self.delivery, 'balances': self.balances, 'progress': self.facts}.get(phase, {'live': True})

    def ready(self, name):
        if not all((self.state / f).is_file() for f in ('completed.json', 'progress.json')):
            raise AssertionError('activation before cluster checkpoint')
        self.alive.append(name)

    def run(self, name, command, payload=None):
        action = command.split()[-1]
        self.calls.append((name, action))
        if action == 'expected':
            assert name == 'c1'
            return json.dumps({n: {self.inventory['hosts'][n]['role'] + '.json': {'name': n}}
                               for n in payload['names']})
        if action == 'files':
            if payload != dict(saved=self.record, live={'live': True}):
                raise AssertionError('wrong projection input')
            role = self.inventory['hosts'][name]['role']
            return json.dumps(self.models.get(name, {role + '.json': {'name': name}}))
        if command in ('hydra-fleet-install receive credentials', 'hydra-fleet-install check-inputs'):
            if payload.get('credentials', payload)['password'] == 'stale-backup':
                raise SystemExit('role login failed: ' + name)
        if action == 'check-inputs':
            assert command == 'hydra-fleet-install check-inputs'
            self.probes[name] = payload
            expected = {'credentials', 'config'}
            if self.receipt and self.inventory['hosts'][name]['role'] == 'control':
                expected.add('roster')
                assert payload['roster'] == self.receipt['roster']
            assert set(payload) == expected
            if name == self.wrong_scope:
                if payload['roster'] != self.scopes:
                    raise AssertionError('wrong roster in controller probe')
                raise SystemExit('live roster scope mismatch: ledger_b')
            return '' if name == self.interrupted else 'validated'
        if action == 'validKeys':
            return json.dumps(payload == self.record['bindings']['keys'])
        if action == 'preparing':
            return json.dumps(payload['live']['verified'])
        verb = command.split()[1]
        if verb in ('journal', 'journal-receipt', 'setup', 'setup-receipt'):
            kind = verb.split('-')[0]
            lane = name[-1] if kind == 'journal' else action
            stage = kind + '-' + lane
            if verb.endswith('-receipt'):
                if stage not in self.saved:
                    raise SystemExit('no durable host receipt')
                return self.saved[stage]
            if not self.state.joinpath(stage + '-started.json').is_file() or stage in self.issued:
                raise AssertionError('missing intent or duplicate submission')
            self.fresh = False
            self.issued.append(stage)
            result = 'hydra-journal-v1:' + lane * 64 if kind == 'journal' else json.dumps(self.record['receipt_' + lane])
            self.saved[stage] = result
            if self.lost == stage:
                raise TimeoutError(stage)
            return result
        if action == 'roster':
            if not self.state.joinpath('roster-started.json').is_file():
                raise AssertionError('roster without intent')
            assert not self.receipt
            self.receipt = dict(record=self.record, roster=[row.copy() for row in self.scopes])
            if self.lose_roster:
                raise TimeoutError('lost SSH reply')
        if action in ('roster', 'receipt'):
            if not self.receipt:
                raise SystemExit('no roster receipt')
            return json.dumps(self.receipt)
        if action == 'installation':
            if payload.get('saved', self.record) != self.record:
                raise SystemExit('foreign record')
            return json.dumps(self.record)
        if action not in ('credentials', 'match-credentials', 'config'):
            raise AssertionError(command)


class OperatorTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.keys = {'staging': {'c1': 'one', 'c2': 'two'}, 'artifact': 'out'}
        self.record = dict(bindings={'keys': self.keys}, history='original', version=1,
                           authorities=['hydra-journal-v1:' + lane * 64 for lane in 'ab'],
                           successors={'a': 'b', 'b': 'a'})
        for lane, authority in zip('ab', self.record['authorities'], strict=True):
            rule = dict(profile='lane-' + lane, authority=authority)
            self.record['receipt_' + lane] = dict(jobset=lane, groupedManaged=True, managedWarmQueue=dict(rule=rule))
        op.publish(self.state / 'public.json', self.keys)
        self.inputs = self.state / 'inputs'
        self.inputs.mkdir(mode=0o700)
        for name, content in {'staging-c1': 'one', 'staging-c2': 'two', 'artifacts': 'out',
                              'ca.pem': 'cert', 'password-control': 'controller', 'password-worker': 'worker',
                              'password-eval-a': 'alpha', 'password-eval-b': 'beta'}.items():
            private_file(self.inputs / name, content)
        self.enterContext(patch.object(op, 'public_key', side_effect=lambda key: key))
        self.io = FakeRoles(self.record, self.state)
        self.operator = op.Operator(self.io, self.state)
        self.preparing = self.state / 'preparing.json'
        self.completed = self.state / 'completed.json'
        self.progress = self.state / 'progress.json'
        self.pending_record = self.state / 'pending.json'
        self.roster_intent = self.state / 'roster-started.json'

    def apply(self, *actions, renderer=None):
        for action in actions:
            self.operator.apply(action, renderer=renderer)

    def pending(self, *, prepared=False):
        if not prepared:
            self.apply('prepare', 'configure')
        self.assertFalse(self.io.alive)
        self.assertRaisesRegex(TimeoutError, 'lost SSH reply', self.apply, 'finalize')
        self.assertTrue(self.roster_intent.exists())
        self.assertFalse(self.completed.exists())
        self.assertFalse(self.io.alive)

    def installed(self, *, without=(), checkpoint=True, prepared=False):
        self.pending(prepared=prepared)
        self.apply('finalize')
        if checkpoint:
            self.apply('checkpoint')
        self.assertFalse(self.io.alive)
        self.io.calls.clear()
        for name in without:
            (self.inputs / name).unlink()

    def assert_inspections_only(self, *extra, since=0):
        self.assertFalse(self.io.alive)
        self.assertFalse({cmd for _, cmd in self.io.calls[since:]} - {'describe', 'installation', *extra})

    def refuse(self, action, reason, **kwargs):
        if isinstance(action, str):
            action = partial(self.apply, action, **kwargs)
        self.assertRaisesRegex(SystemExit, reason, action)

    def assert_roster_once(self, *, recovered=False):
        self.assertEqual(self.io.calls.count(('c1', 'roster')), 1)
        if recovered:
            self.assertEqual(self.io.calls.count(('c1', 'receipt')), 1)

    def assert_restored(self, action, services):
        self.apply(action)
        self.assertEqual(self.io.alive, services)
        self.assertEqual({host for host, _ in self.io.calls}, set(services))
        self.assertFalse({'journal', 'roster', 'provision', 'setup'} & {cmd for _, cmd in self.io.calls})

    def reject_changes(self, attempt, row, **changes):
        for key, value in changes.items():
            with self.subTest(key=key, value=value), patch.dict(row, {key: value}), self.assertRaises(ValueError):
                attempt()

    def lose_preparation(self, stage, action='prepare', *, operator=None):
        self.io.lost = stage
        self.assertRaisesRegex(TimeoutError, stage, (operator or self.operator).apply, action)

    def lose_registration(self):
        register = self.initial_fixture()
        self.registrations.side_effect = TimeoutError('registration reply lost')
        self.assertRaises(TimeoutError, register)
        return register

    def reject_host(self, target, *, shared=False, actual=False, version='registration-v2',
                    workload=None, installed=None):
        # Exercise the real inventory comparison on a mixed fleet before any transfer.
        deployment = dict(endpoints={}, writer='w', cache={}, staging={})
        hosts = self.io.inventory['hosts']

        def reply(name, command):
            self.assertEqual(command, 'hydra-fleet-install describe')
            result = dict(deployment, name=name, host=hosts[name])
            model = installed if name == target else workload
            if model is not None:
                result['workload'] = model
            mode = actual if name == target else shared
            if mode:
                result['shared_evaluation'] = mode
            if name != target or version is not None:
                result['registration'] = 'registration-v2' if name != target else version
            return json.dumps(result)

        tx = Mock(spec=op.Transport, inventory=self.io.inventory | deployment, run=Mock(side_effect=reply))
        if workload is not None:
            tx.inventory['workload'] = workload
        if shared:
            tx.inventory['shared_evaluation'] = True
        with patch.object(self.io, 'describe', partial(op.Transport.describe, tx)):
            self.refuse('prepare', target + ': wrong installed host')
        self.assertEqual([c.args[0] for c in tx.run.call_args_list], ['c1'] if target == 'c1' else list(hosts))
        self.assertFalse(self.io.calls or self.preparing.exists())

    def test_inventory_must_match_the_packaged_workload(self):
        with patch.dict(os.environ, HYDRA_VM_WORKLOAD='null'):
            op.check_packaged_workload({})
            for foreign in (dict(workload=WORKLOAD), dict(workload=None), dict(site=WORKLOAD)):
                self.refuse(partial(op.check_packaged_workload, foreign), 'workload')
        with patch.dict(os.environ, HYDRA_VM_WORKLOAD=json.dumps(WORKLOAD)):
            op.check_packaged_workload(dict(workload=WORKLOAD))
            for foreign in ({}, dict(workload=dict(WORKLOAD, version=True))):
                self.refuse(partial(op.check_packaged_workload, foreign), 'workload')

    def test_mixed_workload_refused_before_first_credential_probe(self):
        self.reject_host('w2', installed=WORKLOAD)
        self.reject_host('w2', workload=WORKLOAD)
        self.reject_host('w2', workload=WORKLOAD, installed=dict(WORKLOAD, inputs=WORKLOAD['inputs'] | {'b': 'other'}))

    def test_mixed_evaluator_routing_refused_before_provisioning(self):
        for expected, actual in ((True, False), (False, True), (True, 1)):
            self.reject_host('w2', shared=expected, actual=actual)

    def test_incompatible_role_refused_before_first_transfer(self):
        for target, version in (('c1', None), ('w2', None), ('w2', 'registration-v1')):
            self.reject_host(target, version=version)

    def test_preparation_intent_requires_the_same_stream(self):
        self.lose_preparation('journal-a')
        before = self.io.calls.copy()
        old = json.loads(self.preparing.read_text())
        old.pop('registration', None)
        self.preparing.write_text(json.dumps(old))
        self.refuse('resume-prepare', 'changed preparation')
        self.assertEqual(self.io.calls, before)

    def test_preparation_binds_original_vm_owner_through_recovery(self):
        def refuse_changed_owner(*actions):
            before = self.io.calls.copy()
            with patch.object(self.io, 'owner', '000000000000'):
                for action in actions:
                    self.refuse(action, 'changed preparation')
            self.assertEqual(self.io.calls, before)

        self.lose_preparation('journal-a')
        self.assertEqual(op.load(self.preparing)['owner'], self.io.owner)
        refuse_changed_owner('resume-prepare')
        self.apply('resume-prepare')
        refuse_changed_owner('configure', 'finalize')
        self.pending(prepared=True)
        refuse_changed_owner('finalize')
        self.apply('finalize')
        self.assert_roster_once()

    def test_completed_restore_cannot_rebind_or_lose_the_original_owner(self):
        self.installed()
        before = self.progress.read_bytes()
        original = op.load(self.preparing)
        with patch.object(self.io, 'owner', '000000000000'):
            for action in ('activate', 'checkpoint', 'verify', 'restore-controllers', 'reinstall'):
                self.refuse(action, 'changed preparation')
        with patch.object(self.io, 'owner', None):
            self.refuse('verify', 'missing VM owner')
        self.preparing.write_text(json.dumps({k: v for k, v in original.items() if k != 'owner'}))
        self.refuse('verify', 'changed preparation')
        self.preparing.unlink()
        self.refuse('restore-services', 'missing original preparation')
        self.assertEqual(self.progress.read_bytes(), before)
        self.assert_inspections_only()

    def test_completed_restore_requires_both_original_workload_bindings(self):
        self.io.inventory = dict(self.io.inventory, workload=WORKLOAD)
        self.record['bindings']['workload'] = WORKLOAD
        self.installed()
        floor = self.progress.read_bytes()
        for path, reason in [(self.preparing, 'changed preparation'), (self.completed, 'changed installation workload')]:
            original = path.read_text()
            data = json.loads(original)
            binding = data['inventory'] if path == self.preparing else data['record']['bindings']
            for change in ({}, dict(workload=dict(WORKLOAD, directory='other'))):
                binding.pop('workload', None)
                binding.update(change)
                path.write_text(json.dumps(data))
                for action in ('restore-controllers', 'checkpoint', 'verify', 'reinstall'):
                    self.refuse(action, reason)
            path.write_text(original)
        self.assert_inspections_only()
        self.assertEqual(self.progress.read_bytes(), floor)
        self.io.calls.clear()
        with patch.object(self.io, 'pins', [['replacement']]):
            self.assert_restored('restore-controllers', ['c1', 'c2'])

    def test_native_replacement_must_keep_original_subscription(self):
        self.io.owner = '11111111-1111-1111-1111-111111111111'
        self.io.inventory = dict(self.io.inventory, provider='azure', account=self.io.owner)
        self.installed()
        other = '22222222-2222-2222-2222-222222222222'
        with patch.object(self.io, 'owner', other), patch.dict(self.io.inventory, account=other):
            self.refuse('activate', 'changed preparation')
            self.refuse('restore-controllers', 'changed preparation')
        self.assert_inspections_only()
        with patch.object(self.io, 'pins', [['replacement']]):
            self.apply('restore-controllers')
        self.assertEqual(self.io.alive, ['c1', 'c2'])

    def test_fixture_has_no_cloud_owner(self):
        self.io.fixture = True
        del self.io.owner
        private_file(self.inputs / 'garage', 'fixture')
        self.io.lose_roster = False
        self.apply('prepare')
        self.assertNotIn('owner', op.load(self.preparing))
        self.apply('finalize')
        self.assertEqual(op.load(self.completed), dict(record=self.record, roster=self.io.scopes))
        self.assertNotIn(('c1', 'receipt'), self.io.calls)
        self.apply('checkpoint', 'activate')

    def test_all_four_replies_lost_with_receipts(self):
        for i, stage in enumerate(STAGES):
            attempt = op.Operator(self.io, self.state)
            self.lose_preparation(stage, 'resume-prepare' if i else 'prepare', operator=attempt)
            self.refuse('prepare', 'operator state exists')
            self.assertFalse(self.pending_record.exists() or self.io.alive)
        self.apply('resume-prepare')
        self.assertEqual(op.load(self.pending_record), self.record)
        self.assertEqual(self.io.issued, STAGES)
        self.assertCountEqual(self.io.recipients('credentials'), self.io.inventory['hosts'])
        self.assertFalse(self.io.alive)
        self.refuse('resume-prepare', 'operator state exists')

    def test_replicated_journals_recover_on_original_host_but_enable_every_listener(self):
        # Replica names sort after the original pair. Reordering JSON object
        # members between attempts must not move an outstanding writer intent.
        hosts = self.io.inventory['hosts']
        expanded = hosts | {'replica-b': hosts['eb'], 'replica-a': hosts['ea']}
        self.io.inventory = {'hosts': expanded}
        self.lose_preparation('journal-a', operator=op.Operator(self.io, self.state))
        calls = self.io.calls.copy()
        switched = expanded | {'ea': hosts['eb'], 'eb': hosts['ea']}
        self.io.inventory = {'hosts': switched}
        with self.assertRaisesRegex(SystemExit, 'changed preparation'):
            op.Operator(self.io, self.state).apply('resume-prepare')
        self.assertEqual(self.io.calls, calls)
        self.io.inventory = {'hosts': dict(reversed(expanded.items()))}
        self.operator = op.Operator(self.io, self.state)
        self.apply('resume-prepare')
        self.assertEqual([(host, verb) for host, verb in self.io.calls if verb.startswith('journal')],
                         [('ea', 'journal'), ('ea', 'journal-receipt'), ('eb', 'journal')])
        self.assertEqual(self.io.issued, STAGES)
        self.apply('configure')
        self.installed(prepared=True)
        services = ['ea', 'eb', 'replica-a', 'replica-b', 'c1', 'c2']
        for action in ('activate', 'restore-services'):
            self.io.calls.clear()
            self.io.alive.clear()
            self.apply(action)
            self.assertEqual(self.io.alive, services)
        for verb in ('files', 'check-inputs', 'credentials', 'config'):
            self.assertCountEqual(self.io.recipients(verb), services, verb)

    def test_uncertain_journal_never_replayed(self):
        self.lose_preparation('journal-a')
        self.io.saved.clear()
        self.refuse('resume-prepare', 'no durable host receipt')
        self.assertEqual(self.io.issued, ['journal-a'])
        self.assertFalse(self.pending_record.exists() or self.io.alive)

    def test_first_group_rechecked_before_attachment(self):
        self.lose_preparation('setup-a')
        self.io.diverged = True
        self.refuse('resume-prepare', 'binding mismatch')
        self.io.diverged = False
        with patch.object(self.io, 'pins', [['replacement']]):
            self.refuse('resume-prepare', 'changed preparation')
        with patch.dict(self.io.saved, {'journal-a': 'hydra-journal-v1:' + 'c' * 64}):
            self.refuse('resume-prepare', 'earlier receipt')
        self.operator.steps['setup-a'].unlink()
        self.refuse('resume-prepare', 'unexpected DB prefix')
        self.assertEqual(self.io.issued, STAGES[:3])
        self.assertFalse(self.pending_record.exists() or self.io.alive)

    def test_lost_reply_uses_only_final_receipt(self):
        self.pending()
        op.Operator(self.io, self.state).apply('finalize')
        self.assert_roster_once(recovered=True)
        self.assertFalse(self.io.alive)
        self.apply('checkpoint', 'activate')
        self.assertEqual(self.io.alive, ['ea', 'eb', 'c1', 'c2'])
        self.apply('reinstall')
        self.assert_roster_once()
        self.assertNotIn('w1', self.io.alive)

    def test_successful_writer_reply_still_needs_independent_scopes(self):
        self.io.lose_roster = False
        self.apply('prepare')
        wrong = [self.io.scopes[0], dict(lane='b', scope='cc')]
        with patch.object(self.io, 'owner_scopes', wrong):
            self.refuse('finalize', 'roster checkpoint mismatch')
        self.assertIsNotNone(self.io.receipt)
        self.assertTrue(self.roster_intent.exists())
        self.assertFalse(self.completed.exists())
        self.apply('finalize')
        self.assert_roster_once(recovered=True)
        self.assertEqual(op.load(self.completed), self.io.receipt)

    def test_lost_reply_never_adopts_new_scopes_before_or_after_completion(self):
        self.shared_record()
        self.pending()
        a, b = self.io.scopes
        before = len(self.io.calls)
        original = self.progress.read_bytes()
        for action in ('finalize', 'checkpoint', 'verify', 'restore-controllers'):
            if action == 'checkpoint':
                self.apply('finalize')
                self.assertEqual(op.load(self.completed), dict(record=self.record, roster=[a, b]))
            for scopes in (None, [], [a], [b, a], [a, dict(b, scope='')], [dict(a, scope='cc'), b],
                           [dict(a, scope=b['scope']), dict(b, scope=a['scope'])]):
                with self.subTest(action=action, scopes=scopes), patch.object(self.io, 'scopes', scopes):
                    self.refuse(action, 'invalid roster scopes|roster checkpoint mismatch')
                    self.assertEqual(self.completed.exists(), action != 'finalize')
            self.assertEqual(self.progress.read_bytes(), original)
        self.assert_inspections_only('receipt', since=before)
        self.assert_roster_once()
        self.apply('checkpoint', 'verify')

    def test_installation_validity_does_not_imply_release(self):
        self.installed()
        frozen = self.progress.read_bytes()
        self.apply('verify-released', renderer='c2')
        for db, count in self.io.balances.items():
            for field in count:
                count[field] = 2
                self.apply('verify')
                self.refuse('verify-released', 'outstanding ledger obligations: .*' + db)
                count[field] = 0
        self.assert_inspections_only()
        self.assertEqual(self.progress.read_bytes(), frozen)

    def test_no_false_zero_from_incomplete_or_malformed_balances(self):
        self.installed()
        original = self.io.balances.pop('ledger_b')
        for value in (None, {}, *[dict(original, held=x) for x in (-1, False, '0', 0.0, None)], dict(original, extra=0)):
            if value is not None:
                self.io.balances['ledger_b'] = value
            self.refuse('verify-released', 'incomplete or invalid ledger balances')
        self.io.balances['ledger_b'] = original
        self.io.facts['ledger_b'] = ['b' * 64]
        self.apply('checkpoint')
        self.io.facts['ledger_b'] = []
        self.refuse('verify-released', 'progress regressed: ledger_b')

    def installed_delivery(self):
        self.installed()
        return {db: row['tokens'] for db, row in self.io.delivery.items()}

    def test_settlement_matches_each_accepted_registration_once_across_all_ledgers(self):
        rows = self.installed_delivery()
        frozen = self.progress.read_bytes()
        self.apply('verify-settled', renderer='c2')
        a, b, other = [n * 64 for n in 'abc']
        first, second = '1' * 64, '2' * 64
        left, right = '5' * 64, '6' * 64
        prefix_a, prefix_b = 'd' * 64, 'e' * 64
        source_b = [b, second, None, None, second]
        ledger_b = [b, second, right, prefix_b, None]
        rows['source_a'].append([a, first, None, None, first])
        rows['source_b'].append(source_b)
        self.apply('verify-released')
        self.refuse('verify-settled', 'successful evaluations differ: a')
        ca, cb, extra = [a, None, left, None, None], [b, None, right, None, None], [other, None, right, None, None]
        rows['managed'].extend([cb, ca])
        rows['ledger_b'].append(ledger_b)
        for altered in (ledger_b.copy(), [a, second, left, prefix_a, None]):
            rows['ledger_a'][:] = [altered]
            self.refuse('verify-settled', 'successful evaluations differ: a')
        rows['ledger_a'][:] = [[a, first, left, prefix_a, None]]
        swapped = [[a, None, right, None, None], [b, None, left, None, None]]
        for children in ([ca], [ca, extra], [ca, cb, extra], [ca, cb, ca], swapped):
            with self.subTest(children=children), patch.dict(self.io.delivery['managed'], tokens=children):
                self.assertRaises(SystemExit, self.apply, 'verify-settled')
        # Duplicate an invocation across sources, with otherwise matching ledgers.
        source_b[0] = ledger_b[0] = a
        with patch.dict(self.io.delivery['managed'], tokens=[ca]):
            self.refuse('verify-settled', 'overlapping invocation ranges')
        source_b[0] = ledger_b[0] = b
        rows['journal_a'].append([a, None, None, prefix_a, [0, True, 2, first]])
        rows['journal_b'].append([b, None, None, prefix_b, [0, True, 2, second]])
        self.refuse('verify-settled', 'unwitnessed trigger registrations: source_a')
        self.assertEqual(self.progress.read_bytes(), frozen)
        self.io.facts.update(source_a=['7' * 64], source_b=['8' * 64])
        self.apply('checkpoint')
        frozen = self.progress.read_bytes()
        self.apply('verify-settled')
        # Our latest backup predates evaluation, but not registration.
        # Loss or a changed prefix in just the journal must still refuse.
        for stale in ([], [[a, None, None, prefix_b, [0, True, 2, second]]], [[other, None, None, prefix_a, [0, True, 2, first]]]):
            with patch.dict(self.io.delivery['journal_a'], tokens=stale):
                self.apply('verify-released')
                self.refuse('verify-settled', 'sealed journal and successful evaluations differ: a')
        self.apply('verify-settled')
        with patch.dict(self.io.facts, source_a=['9' * 64]):
            self.refuse('verify-settled', 'progress regressed: source_a')
        self.io.balances['ledger_b']['held'] = 2
        self.refuse('verify-settled', 'outstanding ledger obligations: .*ledger_b')
        self.assert_inspections_only()
        self.assertEqual(self.progress.read_bytes(), frozen)

    def shared_record(self):
        self.record.update(evaluationRouting='shared-v1', successors={'a': 'b', 'b': 'b'})
        self.record['receipt_b']['managedWarmQueue']['rule']['authority'] = self.record['authorities'][0]

    def test_explicit_routing_and_both_receipt_bindings(self):
        primary, recovery = self.record['authorities']
        self.assertEqual(op.journal_routes(self.record), {'a': ('a', 'b'), 'b': ('b', 'a')})
        for change in [dict(evaluationRouting='shared-v1'), dict(evaluationRouting=None),
                       dict(successors={'a': 'b', 'b': 'b'}), dict(authorities=[recovery, primary])]:
            with self.subTest(legacy=change), self.assertRaises(SystemExit):
                op.journal_routes(self.record | change)
        self.shared_record()
        for version in (1, 2):
            self.assertEqual(op.journal_routes(dict(self.record, version=version)), {'a': ('a', 'b'), 'b': ('a', 'b')})
        for change in [dict(version=True), dict(evaluationRouting='other'), dict(successors={'a': 'b'}),
                       dict(successors={'a': 'b', 'b': 'a'}), dict(authorities=[primary]),
                       dict(authorities=[primary, primary]), dict(authorities=[primary, 'not-a-journal'])]:
            with self.subTest(shared=change), self.assertRaises(SystemExit):
                op.journal_routes(self.record | change)
        for lane in 'ab':
            rule = self.record['receipt_' + lane]['managedWarmQueue']['rule']
            for change in [dict(authority=recovery), dict(profile='other')]:
                with self.subTest(lane=lane, change=change), patch.dict(rule, change), self.assertRaises(SystemExit):
                    op.journal_routes(self.record)
        del self.record['evaluationRouting']
        self.assertRaises(SystemExit, op.journal_routes, self.record)

    def test_delivery_uses_the_verified_capsule_not_a_later_progress_file(self):
        self.shared_record()
        self.installed()
        self.operator.require_delivery()  # distributed capacity shrinks use this pair directly
        completed = op.load(self.completed)
        replica = op.Operator(self.io, self.state)
        replica.check_progress(completed)
        self.refuse(replica.require_delivery, 'verified installation')
        facts = dict(self.io.facts, ledger_b=['b' * 64])
        changed = op.progress_witness(completed, facts)
        original = op.load(self.progress)
        for replacement in [dict(original, facts=facts), changed]:
            op.publish(self.progress, replacement, advance=True)
            self.refuse(self.operator.require_delivery, 'changed progress witness')

    def test_shared_journals_for_both_sources_and_only_authorized_successors(self):
        self.shared_record()
        rows = self.installed_delivery()
        for lane in 'ab':
            key, enrollment, trigger, selection, pages, prefix = [lane + c * 63 for c in '123456']
            self.io.facts['source_' + lane].append(enrollment)
            rows['source_' + lane].append([key, enrollment, None, None, trigger])
            rows['ledger_' + lane].append([key, enrollment, selection, pages, None])
            rows['managed'].append([key, None, selection, None, None])
            rows['journal_a'].append([key, None, None, pages, [0, True, 2, prefix]])
        self.apply('checkpoint')
        self.apply('verify-settled', renderer='c2')
        # A complete, sealed, legacy-shaped split must not pass as shared.
        primary, recovery = rows['journal_a'], rows['journal_b']
        recovery.append(primary.pop())
        self.refuse('verify-settled', JOURNAL_MISMATCH)
        primary.append(recovery.pop())
        for lane, original in zip('ab', primary, strict=True):
            ledger, = rows['ledger_' + lane]
            retirement = lane * 64
            prefix = original[4][3]
            recovery.append([ledger[0], None, None, ledger[3], [1, True, 2, prefix]])
            self.refuse('verify-settled', 'unexpected journal attempt: b')
            original[3:] = [prefix, [0, False, 1, prefix]]
            ledger[4] = [rows['source_' + lane][0][4], 'external-termination', prefix, retirement]
            self.io.facts['ledger_' + lane].append(retirement)
            self.refuse('verify-settled', 'unwitnessed evaluator retirement: ' + lane)
            self.apply('checkpoint', 'verify-settled')
        # Both grants and child pins still match; only B's physical slots
        # have been swapped to the old routing.
        primary[1], recovery[1] = recovery[1], primary[1]
        self.refuse('verify-settled', JOURNAL_MISMATCH)

    def test_successor_requires_both_attempts_bound_trigger_and_witnessed_retirement(self):
        rows = self.installed_delivery()
        identity, enrollment, trigger, prefix, late, selected, pages, retirement = [k * 64 for k in '12345678']
        self.io.facts['source_b'] = [enrollment]
        rows['source_b'].append([identity, enrollment, None, None, trigger])
        transfer = [trigger, 'external-termination', prefix, retirement]
        rows['ledger_b'].append([identity, enrollment, selected, pages, transfer])
        rows['managed'].append([identity, None, selected, None, None])
        original = [identity, None, None, prefix, [0, False, 1, prefix]]
        replacement = [identity, None, None, pages, [1, True, 2, late]]
        primary, recovery = rows['journal_b'], rows['journal_a']
        primary.append(original)
        recovery.append(replacement)
        self.apply('checkpoint')
        self.refuse('verify-settled', 'unwitnessed evaluator retirement')
        self.io.facts['ledger_b'] = [retirement]
        self.apply('checkpoint', 'verify-settled')
        # The shared layout is equally invalid for this legacy installation.
        primary[0], recovery[0] = replacement, original
        self.refuse('verify-settled', JOURNAL_MISMATCH)
        primary[0], recovery[0] = original, replacement
        for target, index, wrong in ((transfer, 0, late), (transfer, 1, 'journal-quiescent'), (transfer, 3, late),
                                     (original, 3, late), (original[4], 0, 1), (original[4], 1, True),
                                     (original[4], 2, 2), (original[4], 3, late), (replacement, 3, late),
                                     (replacement[4], 0, 0), (replacement[4], 1, False), (replacement[4], 2, 1)):
            prior, target[index] = target[index], wrong
            with self.subTest(target=target, index=index, wrong=wrong):
                self.assertRaises(SystemExit, self.apply, 'verify-settled')
            target[index] = prior
        with patch.dict(self.io.delivery['journal_a'], tokens=[]):
            self.refuse('verify-settled', JOURNAL_MISMATCH)
        original[3:] = [late, [0, True, 2, prefix]]
        self.refuse('verify-settled', JOURNAL_MISMATCH)
        transfer[1] = 'journal-quiescent'
        transfer[3] = '9' * 64
        self.io.facts['ledger_b'].append(transfer[3])
        self.refuse('verify-settled', 'unwitnessed evaluator retirement')
        self.apply('checkpoint', 'verify-settled')
        for target in (original[4], replacement):
            saved, target[3] = target[3], late
            self.refuse('verify-settled', JOURNAL_MISMATCH)
            target[3] = saved
        self.apply('verify-settled')
        self.io.facts['ledger_b'] = []
        self.refuse('verify', 'progress regressed: ledger_b')

    def test_settlement_requires_complete_delivery_observations(self):
        self.installed()
        for db in DELIVERY:
            empty = self.io.delivery.pop(db)
            self.refuse('verify-settled', 'incomplete delivery evidence')
            for bad in (None, {}, dict(invalid=0, tokens=[]), *(dict(empty, format=v) for v in (*range(1, 7), 7.0)),
                        dict(empty, invalid=1), dict(empty, invalid=False),
                        dict(empty, tokens=''), dict(empty, tokens=['x']), dict(empty, tokens=[None])):
                self.io.delivery[db] = bad
                self.refuse('verify-settled', 'invalid or unsuccessful delivery evidence: ' + db)
            self.io.delivery[db] = empty

    def test_both_intents_required_before_checkpoint_and_activation(self):
        self.installed(checkpoint=False)
        for action in ('checkpoint', 'activate'):
            floor = self.progress.read_bytes()
            for path in self.pending_record, self.roster_intent:
                with self.subTest(action=action, missing=path.name):
                    original = path.read_bytes()
                    path.unlink()
                    self.assertRaises(FileNotFoundError, self.apply, action)
                    op.publish(path, self.record | {'version': True})
                    self.refuse(action, 'original')
                    path.write_bytes(original)
                    self.assertEqual(self.progress.read_bytes(), floor)
                    self.assert_inspections_only()
            self.apply(action)

    def test_no_ingress_before_initial_progress_floor(self):
        self.installed(checkpoint=False)
        for action in ('activate', 'reinstall', 'restore-controllers', 'restore-services'):
            self.refuse(action, 'missing progress witness')
        self.io.facts['source_a'] = ['b' * 64]
        seed = self.progress.read_bytes()
        self.refuse('checkpoint', 'missing progress witness')
        self.assert_inspections_only()
        self.assertEqual(self.progress.read_bytes(), seed)

    def test_original_provisioner_required_until_completion(self):
        self.apply('prepare')
        self.io.calls.clear()
        for action in ('configure', 'finalize'):
            with patch.object(self.io, 'pins', [['replacement']]):
                self.refuse(action, 'changed preparation')
            with patch.dict(self.io.saved, clear=True):
                self.refuse(action, 'no durable host receipt')
            for lane in 'ab':
                foreign = self.record['receipt_' + lane] | {'project': 'other'}
                with patch.dict(self.io.saved, {'setup-' + lane: json.dumps(foreign)}):
                    self.refuse(action, 'wrong setup receipt: ' + lane)
        self.assert_inspections_only('a', 'b')
        self.assertFalse(self.roster_intent.exists() or self.progress.exists())
        self.pending(prepared=True)
        with patch.object(self.io, 'pins', [['replacement']]):
            self.refuse('finalize', 'changed preparation')
        self.apply('finalize', 'checkpoint')
        with patch.object(self.io, 'pins', [['replacement']]), patch.dict(self.io.saved, clear=True):
            self.apply('restore-controllers')
        self.assertEqual(self.io.alive, ['c1', 'c2'])

    def assert_no_roster_write(self, reason, *actions):
        self.io.calls.clear()
        for action in actions:
            self.refuse(action, reason)
        self.assert_inspections_only()
        self.assertFalse(self.roster_intent.exists())

    def test_existing_work_before_first_roster_write(self):
        self.apply('prepare')
        self.io.facts['managed'] = ['unexpected enrollment']
        self.assert_no_roster_write('unused lanes', 'configure', 'finalize')

    def test_stale_backup_cannot_repeat_partial_installation(self):
        self.pending()
        self.roster_intent.unlink()  # backup from just before roster DDL
        self.assert_no_roster_write('absence of roster', 'finalize', 'configure')

    def test_unconfirmed_ddl_never_resubmitted(self):
        self.pending()
        before = len(self.io.calls)
        self.refuse('configure', 'already started')
        with patch.object(self.io, 'receipt', None):
            self.refuse('finalize', 'no roster receipt')
        for receipt in (self.record, {'other': 'history'}, dict(record=self.record),
                        dict(self.io.receipt, record=dict(self.record, version=True)),
                        dict(self.io.receipt, extra=True), dict(self.io.receipt, roster=self.io.scopes[::-1])):
            with patch.object(self.io, 'receipt', receipt):
                self.refuse('finalize', 'roster checkpoint mismatch')
        for scopes in ([self.io.scopes[1]], self.io.scopes[::-1], [self.io.scopes[0], dict(lane='b', scope='a')]):
            malformed = dict(self.io.receipt, roster=scopes)
            with patch.object(self.io, 'receipt', malformed), patch.object(self.io, 'scopes', scopes):
                self.refuse('finalize', 'invalid roster scopes')
        self.assert_inspections_only('receipt', since=before)
        self.assert_roster_once()
        self.assertFalse(self.completed.exists())

    def test_explicit_surviving_renderer(self):
        self.installed(checkpoint=False)
        for action, renderer in [('verify', 'w1'), ('checkpoint', 'ea'), ('prepare', 'c2'), ('finalize', 'c2')]:
            self.refuse(action, 'pinned controller', renderer=renderer)
        self.assertFalse(self.io.calls)
        self.apply('checkpoint', 'verify', renderer='c2')
        self.assertEqual(self.io.calls, [('c2', 'describe'), ('c2', 'installation')] * 2)
        self.assertEqual(self.operator.primary, 'c1')

    def admission_fixture(self, *, initial=False):
        self.installed()
        instance = 'i-' + 'a' * 17
        self.io.inventory = dict(self.io.inventory, region='us-east-2',
                                 endpoints={'workers': {'one': dict(host='w1', port=9999)}},
                                 hosts=self.io.inventory['hosts'] | {'w1': dict(role='worker', slot='one', instance_id=instance)})
        self.operator = op.Operator(self.io, self.state)
        self.account = private_file(self.state / 'expected-account', '123456789012')
        self.actor = 'a' * 32
        self.actor_id = Mock(return_value=self.actor)
        self.admission = dict(instanceId=instance, region='us-east-2', account='123456789012',
                              claimant='19', invocation=self.actor)
        common = dict(pool='p', history='h', scope='s', wireHistory='w')
        first = dict(claimant='19', host='w1', port=9999)
        peer = dict(claimant='20', host='w2', port=9998)
        closed = dict(admitted=None, live=None, directoryWorker=None, directoryRevision=0, expectedWorker=None,
                      generation=0, action='waitClosed', held=False, routeReachable=True, directoryMatches=False,
                      directoryDraining=False, drainRequested=False)
        self.observation = first | closed
        self.actual = {'worker.json': dict(common, claimants=['19', '20'], claimant='19', port=9999)}
        self.io.models = {'w1': self.actual}
        if initial:
            self.other = peer | closed
            self.policy = dict(allowReopen=False, members=[first, peer])
            self.group = self.policy.copy()
            self.io.models['c2'] = {'host-group.json': self.policy}
        else:
            self.observation.update(live=self.actor, admitted=self.actor, directoryWorker=self.actor,
                                    action='keepServing', directoryMatches=True, directoryRevision=1)
            self.other = dict(claimant='20', host='w2', live='b' * 32, admitted='b' * 32,
                              directoryWorker='b' * 32, directoryMatches=True)
        self.report = dict(common, status='ok', mode='inspect', members=[self.observation, self.other])
        reference = {'w1': self.actual.copy()}
        run = self.io.run
        self.identity_events = []

        def command(name, cmd, data=None):
            if cmd == 'hydra-fleet-plan expected':
                self.assertEqual((name, data['names']), ('c2', ['w1']))
                return json.dumps(reference)
            if cmd == 'hydra-fleet-plan files':
                self.assertIn(name, self.io.models)
            if cmd in ('hydra-fleet-plan files', 'hydra-fleet-plan installation'):
                return run(name, cmd, data)
            actor = cmd.startswith('systemctl is-active --quiet hydra-worker && systemctl show -p InvocationID')
            if actor or cmd.startswith('hydra-scheduler-postgres inspect-managed-host-group '):
                self.assertEqual(name, 'w1' if actor else 'c2')
                self.identity_events.append(name)
                return self.actor_id() if actor else json.dumps(self.report)
            self.assertTrue(initial, cmd)
            if cmd == 'cat /run/hydra-fleet/worker.json':
                self.assertEqual(name, 'w1')
                return json.dumps(self.actual_worker)
            if cmd.startswith('for u in hydra-gateway '):
                self.assertIn('hydra-scheduler hydra-host-group.timer hydra-host-group', cmd)
                if name == 'c1' and self.busy:
                    raise SystemExit('controller not quiescent')
                return ''
            if cmd == 'cat /run/hydra-fleet/host-group.json':
                return json.dumps(self.group if name == 'c1' else self.policy)
            if 'hydra-scheduler-postgres register-' in cmd:
                self.assertEqual(name, 'c2')
                self.assertTrue(cmd.endswith('hydra-scheduler-postgres register-managed-host-group '
                                             f'"$cfg" 19 {self.actor} --no-advertise --once'))
                self.assertIn('umask 077; cfg=$(mktemp /run/hydra-register.XXXXXXXX)', cmd)
                self.assertIn('trap', cmd)
                self.assertFalse(self.policy['allowReopen'])
                first, other = self.policy['members']
                self.assertNotIn('expectedWorker', first)
                self.assertEqual(data, dict(self.policy, allowReopen=True,
                                            members=[dict(first, expectedWorker=self.actor), other]))
                self.assertTrue(self.intent.is_file())
                if not self.still_closed:
                    self.observation.update(admitted=self.actor, live=self.actor, action='advertise')
                self.registrations(cmd)
                return json.dumps(self.reply)
            self.fail(cmd)

        self.io.run = command

        def inspect():
            account, model, _ = self.operator.worker_context('w1', 'c2')
            return self.operator.capture_admissions({'w1': model}, 'c2', account)['w1']

        return inspect

    def initial_fixture(self):
        self.inspect_admission = self.admission_fixture(initial=True)
        self.registrations = Mock()
        self.intent = self.state / 'register-19.json'
        self.actual_worker = self.actual['worker.json'].copy()
        self.reply = dict(status='registered', pool='p', history='h', claimant='19', admitted=self.actor,
                          directoryUpdated=False, directoryRevision=0, reopened=True, elected=True, epoch=1)
        self.busy = self.still_closed = False
        return partial(self.operator.register_initial, 'w1', 'c2', self.actor)

    def test_initial_registration_never_advertises(self):
        register = self.initial_fixture()
        for issued in (True, False):
            self.assertEqual(register(), dict(self.admission, issued=issued, status='awaiting-advertisement'))
        self.registrations.assert_called_once()
        self.assertEqual(self.identity_events, ['w1', 'c2', 'w1'] * 3)
        self.assertFalse(self.io.alive)
        # A registered gate is not yet positive admission evidence.
        self.assertRaises(ValueError, self.inspect_admission)

    def test_new_provider_uses_original_registration_intents(self):
        self.io.owner = 'my-project'
        self.io.inventory = dict(self.io.inventory, provider='gcp', account='my-project')
        register = self.initial_fixture()
        self.io.inventory.update(region='us-east1', image='projects/demo-image/global/images/nixos')
        worker = self.io.inventory['hosts']['w1']
        worker.update(instance_id='987654321', az='us-east1-b', ip='10.10.1.34', root_volume='disk-1', resource='vm-1')
        self.refuse(register, 'wrong expected VM owner')
        self.registrations.assert_not_called()
        self.account.write_text('other-project')
        with patch.object(self.io, 'owner', 'other-project'), patch.dict(self.io.inventory, account='other-project'):
            self.refuse(register, 'changed preparation')
        self.account.write_text('my-project')
        self.io.instance = lambda name: 'running'
        with patch.object(self.io, 'instance', return_value='stopped'):
            self.refuse(register, 'VM unavailable')
        self.registrations.assert_not_called()
        self.assertTrue(register()['issued'])
        self.assertFalse(register()['issued'])
        with patch.dict(worker, instance_id='987654322'):
            self.refuse(register, 'incompatible registration')
        self.registrations.assert_called_once()

    def test_initial_registration_lost_ack_and_replacement(self):
        register = self.lose_registration()
        with patch.dict(self.observation, admitted='b' * 32):
            self.assertRaisesRegex(ValueError, 'different', register)
        self.assertIs(register()['issued'], False)
        self.registrations.assert_called_once()

    def test_first_registration_never_reopens_after_a_lost_reply(self):
        register = self.lose_registration()
        with patch.object(self.io, 'pins', [['new pin']]):
            self.refuse(register, 'incompatible registration')
        with patch.dict(self.observation, admitted=None, live=None, action='waitClosed'):
            self.refuse(register, 'closed gate')
        self.registrations.assert_called_once()

    def test_first_registration_checks_open_peer_after_lost_ack(self):
        register = self.initial_fixture()
        # w2 previously registered. Its acknowledgement was lost, so the
        # operator has only its original intent and a live open gate.
        self.other.update(admitted='b' * 32, live='b' * 32, action='advertise')
        self.io.inventory['hosts']['w2'] = dict(role='worker', slot='two', instance_id='i-' + 'b' * 17)
        self.io.inventory['endpoints']['workers']['two'] = dict(host='w2', port=9998)
        binding = hashlib.sha256(json.dumps(['123456789012', self.io.inventory, self.io.pins, self.io.record,
                                               self.policy], sort_keys=True).encode()).hexdigest()
        peer = self.state / 'register-20.json'
        op.publish(peer, dict(binding=binding, claimant='20', worker='w2', invocation='b' * 32))
        original = peer.read_bytes()
        for change in [dict(admitted='c' * 32, live='c' * 32), dict(host='w3'), dict(port=7777)]:
            with self.subTest(change=change), patch.dict(self.other, change):
                self.refuse(register, 'incompatible registration|inspected routes')
                self.assertFalse(self.intent.exists())
                self.assertEqual(peer.read_bytes(), original)
                self.registrations.assert_not_called()
        self.assertTrue(register()['issued'])
        self.assertFalse(register()['issued'])
        self.assertEqual(peer.read_bytes(), original)
        self.registrations.assert_called_once()

    def test_unwitnessed_gate_does_not_authorize_new_registration(self):
        register = self.initial_fixture()
        for target, token in [(self.observation, self.actor), (self.other, 'b' * 32)]:
            with patch.dict(target, dict(admitted=token, live=token, action='advertise')):
                self.refuse(register, 'missing or incompatible')
        with patch.object(op, 'publish', side_effect=OSError('storage failure')), self.assertRaises(OSError):
            register()
        self.registrations.assert_not_called()

    def test_first_registration_refuses_changed_or_nonempty_state(self):
        register = self.initial_fixture()
        self.reject_changes(register, self.observation, held=True, live=self.actor, action='advertise',
                            directoryRevision=False, expectedWorker='b' * 32, host='w2', port=1,
                            drainRequested=True, routeReachable=False, admitted='b' * 32)
        self.reject_changes(register, self.other, held=True, generation=1, directoryRevision=1,
                            directoryWorker=self.actor, live=self.actor)
        for change, reason in [(patch.dict(self.group, allowReopen=True), 'controller policy'),
                               (patch.dict(self.actual_worker, scope='foreign'), 'configuration'),
                               (patch.dict(self.io.facts, source_b=['b' * 64]), 'fresh'),
                               (patch.object(self, 'busy', True), 'not quiescent')]:
            with self.subTest(reason=reason), change:
                self.refuse(register, reason)
        for invalid in (None, 'a' * 32 + ' ', 'a' * 31, 'b' * 32):
            self.assertRaises(SystemExit, self.operator.register_initial, 'w1', 'c2', invalid)
        self.actor_id.side_effect = (self.actor, 'c' * 32)
        self.refuse(register, 'worker restarted')
        self.registrations.assert_not_called()

    def test_first_registration_rejects_prepinned_or_reopening_template(self):
        register = self.initial_fixture()
        for actor in ('b' * 32, self.actor):
            with patch.dict(self.policy['members'][0], expectedWorker=actor):
                self.refuse(register, 'first registration')
        with patch.dict(self.policy, allowReopen=True):
            self.refuse(register, 'reopening disabled')
        self.registrations.assert_not_called()
        self.assertFalse(self.intent.exists())

    def test_first_registration_receipt_validation(self):
        register = self.initial_fixture()
        for change in [{'elected': False}, {'epoch': True}, {'epoch': 0}, {'admitted': 'b' * 32}, {'claimant': '20'},
                       {'directoryUpdated': True}, {'history': 'foreign'}, {'reopened': False}, {'directoryRevision': False}]:
            with self.subTest(change=change), self.assertRaisesRegex(SystemExit, 'receipt'):
                op.registration_receipt(self.reply | change, self.actual_worker, self.actor)
        self.reply.update(elected=False)
        self.refuse(register, 'receipt')
        self.registrations.assert_called_once()

    def test_first_registration_valid_receipt_without_live_confirmation(self):
        register = self.initial_fixture()
        self.still_closed = True
        for _ in range(2):
            self.refuse(register, 'intent with a closed gate')
        self.registrations.assert_called_once()

    def test_first_registration_actor_changed_after_receipt(self):
        register = self.initial_fixture()
        self.actor_id.side_effect = (self.actor, self.actor, self.actor, 'b' * 32)
        self.refuse(register, 'worker restarted')

    def test_read_only_admission(self):
        inspect = self.admission_fixture()
        before = {p: p.read_bytes() for p in self.state.rglob('*') if p.is_file()}
        self.assertEqual(inspect(), dict(self.admission, admission=self.report))
        self.assertEqual(self.io.calls, [('c2', 'describe'), ('w1', 'describe'), ('c2', 'installation'),
                                         ('w1', 'files')])
        self.assertEqual(self.identity_events, ['w1', 'c2', 'w1'])
        self.assertEqual({p: p.read_bytes() for p in self.state.rglob('*') if p.is_file()}, before)
        self.assertFalse(self.io.alive)

    def test_admission_requires_verified_operator_and_stable_actor(self):
        inspect = self.admission_fixture()
        for worker in (None, 'ea', 'c1'):
            self.assertRaisesRegex(SystemExit, 'select an EC2 worker', self.operator.worker_context, worker, 'c2')
        self.io.fixture = True
        self.refuse(inspect, 'select an EC2 worker')
        self.io.fixture = False
        self.account.chmod(0o644)
        self.refuse(inspect, 'private')
        self.account.chmod(0o600)
        for invalid in ('123456789012\n', '1' * 11, '０' * 12):
            self.account.write_text(invalid)
            self.refuse(inspect, 'invalid expected owner')
        self.account.write_text('123456789012')
        self.assertFalse(self.io.calls)
        for model, reason in [({}, 'missing worker projection'), ({'other': True}, 'projection disagrees')]:
            with patch.dict(self.actual, {'worker.json': model}):
                self.refuse(inspect, reason)
        self.assertEqual(self.identity_events, [])
        self.actor_id.side_effect = (self.actor, 'f' * 32)
        self.refuse(inspect, 'worker restarted')
        self.progress.unlink()
        self.refuse(inspect, 'missing progress witness')

    def test_admission_with_indeterminate_peer_directory_route(self):
        inspect = self.admission_fixture()
        # The peer's configured address differs, but its stored address is
        # hidden: directoryMatches=false can mean that it advertises w1.
        self.other.update(directoryMatches=False)
        self.assertRaisesRegex(ValueError, 'peer directory route', inspect)
        # An explicitly absent entry has no advertised address to hide.
        self.other.update(directoryWorker=None)
        self.assertEqual(inspect()['invocation'], self.actor)

    def test_admission_rejects_inconsistent_actor_and_fleet(self):
        inspect = self.admission_fixture()
        self.reject_changes(inspect, self.report, mode='reconcile', history='other', members=[self.observation])
        self.reject_changes(inspect, self.other, host='w1', live=self.actor)
        self.reject_changes(inspect, self.observation, host='w2', live='f' * 32, port=123, drainRequested=True,
                            directoryDraining=True, held=True, directoryMatches=False)

    def test_mixed_release_requires_every_role_before_any_writes(self):
        self.installed()
        self.apply('preflight')
        hosts = ['c1', 'c2', 'ea', 'eb', 'w1', 'w2']
        self.assertEqual(self.io.recipients('files'), hosts)
        with patch.dict(self.io.models, w2={'evaluator.json': {'name': 'w2'}}):
            for action in ('preflight', 'reinstall'):
                self.refuse(action, 'w2: missing worker projection')
        for host, role, wrong in [('w2', 'worker', 'w1'), ('eb', 'evaluator', 'ea')]:
            with patch.dict(self.io.models, {host: {role + '.json': {'name': wrong}}}):
                self.refuse('reinstall', f'{host}: {role} projection disagrees')
        candidate = self.io.models['c2']['shared-schedule.json']
        with patch.dict(candidate, interval=0):
            self.refuse('reinstall', 'cadence')
        with patch.dict(candidate, lanes=['b', 'a']):
            self.refuse('restore-controllers', 'projections disagree')
        self.assert_inspections_only('expected', 'files')
        self.io.calls.clear()
        self.apply('reinstall')
        first = next(i for i, (_, cmd) in enumerate(self.io.calls) if cmd == 'credentials')
        for action in ('files', 'check-inputs'):
            self.assertEqual(self.io.recipients(action, before=first), hosts)
        self.assertEqual(self.io.alive, ['ea', 'eb', 'c1', 'c2'])

    def test_restore_services_without_worker_authority(self):
        self.installed(without=('artifacts', 'password-worker'))
        self.io.facts['source_a'].append('1' * 64)
        self.apply('checkpoint')
        with patch.dict(self.io.facts, source_a=[]):
            self.refuse('restore-services', 'progress regressed')
            self.refuse('reinstall', 'missing artifact signing key')
            self.assert_inspections_only()
        self.assert_restored('restore-services', ['ea', 'eb', 'c1', 'c2'])

    def expected_inputs(self):
        worker = {'ca.pem': 'cert', 'password': 'worker', 'trusted': 'one two', 'signing': 'out'}
        return {'w1': worker, 'w2': worker,
                'ea': {'ca.pem': 'cert', 'password': 'alpha'}, 'eb': {'ca.pem': 'cert', 'password': 'beta'},
                'c1': {'ca.pem': 'cert', 'password': 'controller', 'input-key': 'one'},
                'c2': {'ca.pem': 'cert', 'password': 'controller', 'input-key': 'two'}}

    def test_incomplete_role_probe_prevents_credentials_and_first_intent(self):
        self.io.interrupted = 'w2'
        self.refuse('prepare', 'w2: invalid host input check')
        self.assertFalse(self.preparing.exists())
        self.assertFalse(self.io.issued or self.io.alive)
        expected = {host: dict(credentials=files, config=None) for host, files in self.expected_inputs().items()}
        self.assertEqual(self.io.probes, expected)
        self.assertTrue(all(c in ('describe', 'validKeys', 'check-inputs') for _, c in self.io.calls))

    def test_stale_service_password_does_not_partially_restore_earlier_roles(self):
        self.installed(without=('artifacts', 'password-worker'))
        # Blank machines each check their own credentials on first receipt.
        # A correct observer password doesn't vouch for any of these logins.
        before = self.progress.read_bytes()
        password = self.inputs / 'password-eval-b'
        password.write_text('stale-backup')
        self.refuse('restore-services', 'role login failed: eb')
        self.assertEqual(self.io.recipients('credentials'), [], 'partial restore of an invalid backup')
        self.assert_inspections_only('expected', 'files', 'check-inputs')
        self.assertEqual(before, self.progress.read_bytes())
        password.write_text('beta')
        self.apply('restore-services')
        self.assertEqual(self.io.recipients('credentials'), ['c1', 'c2', 'ea', 'eb'])

    def test_restore_preflight_before_remote_writes(self):
        self.installed(without=('artifacts', 'password-worker', 'password-eval-a', 'password-eval-b'))
        with patch.object(self.io, 'scopes', self.io.scopes[::-1]):
            self.refuse('restore-controllers', 'roster')
            self.assert_inspections_only()
        with patch.object(self.io, 'wrong_scope', 'c2'):
            self.refuse('restore-controllers', 'roster scope mismatch')
        self.assert_inspections_only('files', 'check-inputs')
        self.assert_restored('restore-controllers', ['c1', 'c2'])

    def test_restore_refuses_ambiguous_backup_documents(self):
        self.installed()
        before = self.progress.read_bytes()
        for file, name in [(self.completed, 'history'), (self.state / 'public.json', 'artifact')]:
            original = file.read_text()
            field = json.dumps(name) + ':'
            self.assertEqual(original.count(field), 1)
            with self.subTest(file=file.name):
                file.write_text(original.replace(field, field + ' "other", ' + field))
                self.assertRaisesRegex(ValueError, 'ambiguous JSON key', self.apply, 'restore-controllers')
                self.assert_inspections_only()
                self.assertEqual(self.progress.read_bytes(), before)
            file.write_text(original)
        self.apply('restore-controllers')
        self.assertEqual(self.io.alive, ['c1', 'c2'])

    def test_registration_requires_exact_controller_json_types(self):
        register = self.initial_fixture()
        self.group['allowReopen'] = 0
        self.refuse(register, 'controller policy differs')
        self.registrations.assert_not_called()
        self.assertFalse(self.intent.exists())
        self.group['allowReopen'] = False
        self.assertTrue(register()['issued'])

    def test_prepare_refuses_wrong_intent_format_type(self):
        self.lose_preparation('journal-a')
        original = self.preparing.read_text()
        for version in (True, 1.0):
            with self.subTest(format=version):
                self.preparing.write_text(json.dumps(dict(json.loads(original), format=version)))
                self.refuse('resume-prepare', 'changed preparation')
                self.assertEqual(self.io.issued, ['journal-a'])
        self.preparing.write_text(original)
        self.apply('resume-prepare')
        self.assertEqual(self.io.issued, STAGES)

    def assert_progress_regression(self, subject, floor):
        for action in ('checkpoint', 'verify', 'restore-controllers', 'restore-services', 'activate', 'reinstall'):
            self.refuse(action, 'progress regressed: ' + subject)
        self.assertEqual(self.progress.read_bytes(), floor)
        self.assert_inspections_only()

    def test_rollback_and_divergent_facts_before_any_transfer(self):
        self.installed(checkpoint=False)
        self.refuse('restore-controllers', 'missing progress witness')
        self.apply('checkpoint')
        for db in DATABASES:
            self.io.facts[db] = ['a' * 64]
        self.apply('checkpoint')
        floor = self.progress.read_bytes()
        self.io.calls.clear()
        for db in DATABASES:
            for missing in ([], ['b' * 64]):
                with self.subTest(db=db, missing=missing), patch.dict(self.io.facts, {db: missing}):
                    self.assert_progress_regression(db, floor)
            self.io.facts[db].append('c' * 64)
        self.apply('verify', 'checkpoint')
        self.assertNotEqual(self.progress.read_bytes(), floor)
        self.apply('reinstall')

    def test_monotonic_directory_before_role_transfers(self):
        self.installed()
        revision = '1' + '0' * 5000
        key, entry = '1' * 64, ['9' * 5000, 'a' * 64]
        self.io.facts['directory'] = {key: entry}
        self.apply('checkpoint')
        self.io.facts['directory'] = {key: [revision, 'b' * 64]}
        self.apply('verify', 'checkpoint')
        self.io.calls.clear()
        floor = self.progress.read_bytes()
        for routes in ({}, {key: entry}, {key: [revision, 'a' * 64]}, {'2' * 64: ['12', 'b' * 64]}):
            with patch.dict(self.io.facts, directory=routes):
                self.assert_progress_regression('executor directory', floor)
        for bad in (10, True, '010', '11.', '0', '-2'):
            self.io.facts['directory'] = {key: [bad, 'a' * 64]}
            self.refuse('checkpoint', 'invalid directory')

    def test_missing_floor_and_rollback_to_empty_is_not_initial_provisioning(self):
        self.installed()
        self.apply('activate')
        self.io.facts['managed'] = ['d' * 64]
        self.apply('checkpoint')
        floor = self.progress.read_bytes()
        self.io.alive.clear()
        self.io.calls.clear()
        self.io.facts['managed'] = []
        self.refuse('checkpoint', 'progress regressed: managed')
        self.progress.unlink()
        for action in ('checkpoint', 'activate', 'reinstall', 'restore-controllers', 'restore-services'):
            with self.assertRaisesRegex(SystemExit, 'missing progress witness'):
                op.Operator(self.io, self.state).apply(action)
        self.assertFalse(self.progress.exists())
        self.assert_inspections_only()
        # Even the original intents and receipt cannot regenerate the floor.
        self.completed.unlink()
        self.refuse('finalize', 'missing progress witness')
        self.assertFalse(self.progress.exists() or self.completed.exists())
        self.progress.write_bytes(floor)
        self.progress.chmod(0o600)
        self.refuse('finalize', 'expected an initial progress reservation')
        self.assertEqual(self.progress.read_bytes(), floor)

    def test_reservation_before_roster_intent(self):
        self.apply('prepare')
        write = op.publish

        def lose_power(path, *args, **kwargs):
            if path == self.roster_intent:
                raise TimeoutError('before roster intent')
            return write(path, *args, **kwargs)

        with patch.object(op, 'publish', side_effect=lose_power), self.assertRaises(TimeoutError):
            self.apply('finalize')
        self.assertNotIn(('c1', 'roster'), self.io.calls)
        seed = self.progress.read_text()
        self.io.calls.clear()
        self.progress.write_text('{"initial": "foreign"}')
        self.refuse('finalize', 'expected an initial progress reservation')
        self.progress.write_text('{"initial": "foreign",' + seed[1:])
        self.assertRaisesRegex(ValueError, 'ambiguous JSON key', self.apply, 'finalize')
        self.assert_inspections_only()
        self.progress.write_text(seed)
        self.pending(prepared=True)
        self.apply('finalize')
        self.assertEqual(self.progress.read_text(), seed)
        self.refuse('verify', 'missing progress witness')
        self.apply('checkpoint', 'verify')
        self.assertNotEqual(self.progress.read_text(), seed)
        self.assert_roster_once()

    def test_witness_cannot_be_reset_on_a_live_installation(self):
        self.installed()
        witness = op.load(self.progress)
        self.io.facts['managed'] = ['d' * 64]
        self.progress.write_text(json.dumps(witness | {'binding': 'old'}))
        self.refuse('checkpoint', 'foreign progress witness')
        self.progress.unlink()
        self.refuse('checkpoint', 'missing progress witness')
        self.io.facts.pop('journal_b')
        self.refuse('checkpoint', 'incomplete progress')

    def test_no_state_is_not_fresh(self):
        self.io.fresh = False
        self.refuse('prepare', 'already provisioned')
        self.assertFalse(self.io.calls)
        self.assertFalse(self.pending_record.exists())

    def test_only_role_specific_inputs(self):
        _, roles = self.operator.inputs(self.io.inventory['hosts'])
        self.assertEqual(roles, self.expected_inputs())
        (self.inputs / 'staging-c2').write_text('one')
        self.refuse('prepare', 'wrong staging key')
        self.assertFalse(self.io.calls)

    def test_trust_rejected_before_first_credential_checkpoint(self):
        # All private keys have matching public keys, but they are not independent.
        (self.inputs / 'artifacts').write_text('one')
        (self.state / 'public.json').write_text(json.dumps(self.keys | {'artifact': 'one'}))
        self.refuse('prepare', 'independent staging')
        self.assertEqual(self.io.calls[-1], ('c1', 'validKeys'))
        self.assertTrue(all(c == 'describe' for _, c in self.io.calls[:-1]))
        self.assertFalse(self.pending_record.exists())

    def test_directory_lock_excludes_simultaneous_operator_and_releases_after_failure(self):
        with self.assertRaises(TimeoutError), op.locked(self.state):
            with self.assertRaises(BlockingIOError), op.locked(self.state):
                self.fail('concurrent state writer')
            raise TimeoutError('lost reply')
        with op.locked(self.state):
            self.assertFalse(self.pending_record.exists())

    def test_checkpoint_permissions_and_no_overwrite(self):
        path = self.pending_record
        op.publish(path, self.record)
        self.assertRaises(FileExistsError, op.publish, path, 'new')
        self.assertEqual(op.load(path), self.record)
        path.chmod(0o644)
        self.assertRaises(SystemExit, op.read, path)
        path.unlink()
        path.symlink_to(self.operator.state / 'public.json')
        self.assertRaises(SystemExit, op.read, path)

    def test_fresh_only_bootstrap(self):
        self.apply('prepare')
        self.refuse('bootstrap', 'do not provision')

    def transport(self):
        private_file(self.state / 'identity', 'fixture')
        private_file(self.state / 'known_hosts', '10.0.0.1 ssh-ed25519 one')
        (self.inputs / 'ca.pem').write_text('-----BEGIN CERTIFICATE-----')
        untrusted = private_file(self.state / 'observer.conf', '[managed]\nhostaddr=other\n')
        self.enterContext(patch.dict(os.environ, PGSERVICEFILE=str(untrusted), PGHOSTADDR='other',
                                     PGSSLMODE='disable', PGPASSWORD='unexpected', HYDRA_STATIC_BOOTSTRAP='test.sql'))
        self.writer = dict(PATH=os.environ['PATH'], PGHOST='infra', PGPORT='5432', PGSSLMODE='verify-full',
                           PGSSLROOTCERT=str(self.inputs / 'ca.pem'), PGCONNECT_TIMEOUT='10', PGPASSFILE='/dev/null')
        return op.Transport(dict(writer='infra', hosts={'10.0.0.1': {}}), self.state, True)

    @patch('subprocess.run')
    @patch.object(op.Transport, 'observe')
    def test_database_preflight(self, check, run):
        tx = self.transport()
        private_file(self.state / 'admin-password', 'fixture-admin')
        run.return_value = Mock(returncode=0, stdout='occupied\n')
        self.refuse(tx.bootstrap, 'already present')
        self.assertEqual(run.call_count, 1)
        check.assert_not_called()
        run.reset_mock()
        run.return_value.stdout = 't\ninitialized\n'
        tx.bootstrap()
        check.assert_called_once_with('fresh')
        logins = [('admin', 'postgres', 'fixture-admin'), ('control', 'source_a', 'controller'),
                  ('worker', 'managed', 'worker'), ('eval_a', 'journal_a', 'alpha'), ('eval_b', 'journal_b', 'beta')]
        for call, (role, db, secret) in zip(run.call_args_list, logins, strict=True):
            self.assertEqual(call.args[0][:8], [*PSQL, 'hydra_' + role, '-d', db])
            self.assertEqual(call.kwargs['timeout'], 180 if role == 'admin' else 20)
            self.assertNotIn('fixture-admin', str(call.args))
            expected = dict(self.writer, PGPASSWORD=secret)
            if role == 'admin':
                expected.update({f'HYDRA_{r.upper()}_PASSWORD': pw for r, _, pw in logins[1:]})
            self.assertEqual(call.kwargs['env'], expected)

    def test_observations_cannot_override_writer(self):
        tx = self.transport()
        forwarded = op.Transport(dict(writer='infra', provider='gcp', hosts={'ctl': dict(ip='10.0.0.1')}),
                                 self.state, False, direct=True)
        expected = dict.fromkeys(DATABASES[:-2], ('control', 'controller'))
        expected.update(journal_a=('eval_a', 'alpha'), journal_b=('eval_b', 'beta'))

        def observe(cmd, *, env, **kwargs):
            path = Path(env['PGSERVICEFILE'])
            self.assertEqual(cmd, ['hydra-fleet-observe', 'live'])
            self.assertEqual(env, dict(PATH=os.environ['PATH'], PGSERVICEFILE=str(path)))
            op.private(path)
            self.assertEqual(path.read_text(), ''.join(
                f'[{db}]\nhost=infra\nport={port}\nsslmode=verify-full\nsslrootcert={self.inputs}/ca.pem\n{addr}'
                f'dbname={db}\nuser=hydra_{role}\npassword={secret}\n' for db, (role, secret) in expected.items()))
            return '{}'

        shell = self.enterContext(patch.object(op.subprocess, 'check_output', side_effect=observe))
        for phase in ('live', 'roster', 'balances', 'delivery', 'progress'):
            self.assertRaisesRegex(SystemExit, 'requires the independent observer', tx.observe, phase)
        with patch.object(tx, 'state', self.state / 'bad\nhost=other'):
            self.assertRaisesRegex(SystemExit, 'CA path', tx.observe, 'fresh')
        with patch.object(forwarded, 'port', '15432\nhostaddr=other'):
            self.assertRaisesRegex(SystemExit, 'invalid database writer', forwarded.observe, 'fresh')
        shell.assert_not_called()
        for client, port, addr in [(tx, '5432', ''), (forwarded, '15432', 'hostaddr=127.0.0.1\n')]:
            client.observe('owner-live')
            self.assertFalse(Path(shell.call_args.kwargs['env']['PGSERVICEFILE']).exists())
        (self.state / 'grants-started.json').touch()
        self.assertRaisesRegex(SystemExit, 'owner observations disabled', tx.observe, 'owner-live')
        private_file(self.inputs / 'observer-password', 'independent\nhost=other')
        self.refuse(tx.observe, 'password format')
        self.assertEqual(shell.call_count, 2)

    @patch('subprocess.check_output')
    def test_observer_projects_the_original_owner_shapes(self, calls):
        tx = self.transport()
        (self.state / 'grants-started.json').touch()
        private_file(self.inputs / 'observer-password', 'independent')
        env = dict(self.writer, PGPASSWORD='independent',
                   PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=10000')
        scopes = dict(a='1122', b='3344')
        rows = {db: dict(db=db, kind=db.split('_')[0], oid=i, sysId='123', field=db)
                for i, db in enumerate(DATABASES, 1)}
        for lane, scope in scopes.items():
            rows['ledger_' + lane]['scope'] = scope
        rows['managed']['scope'] = '5566'
        directory = {'a' * 64: ['9' * 5000, 'b' * 64]}
        order = ['managed', 'journal_a', 'journal_b', 'ledger_a', 'ledger_b', 'source_a', 'source_b']
        facts = {db: [op.fingerprint(db)] for db in order}
        progress = {db: dict(facts=v, directory=directory if db == 'managed' else {}) for db, v in facts.items()}

        def check(phase, replies, sql, expected=None):
            calls.reset_mock()
            calls.side_effect = map(json.dumps, replies.values())
            self.assertEqual(tx.observe(phase), replies if expected is None else expected)
            self.assertEqual(calls.call_args_list, [
                call([*PSQL, 'hydra_observer', '-d', db, '-c', sql], text=True, timeout=30, env=env) for db in replies])

        (self.inputs / 'password-eval-a').unlink()
        sql = 'SELECT evidence FROM hydra_fleet_observer.{} WHERE NOT pg_is_in_recovery()'
        check('balances', dict.fromkeys(LEDGERS, dict(unfinished=1, held=2, unpaired=0)), sql.format('balances'))
        check('delivery', dict.fromkeys(DELIVERY, dict(format=7, invalid=0, tokens=[])),
              "SELECT evidence->'delivery' FROM hydra_fleet_observer.snapshot")
        (self.state / 'grants-started.json').unlink()  # no marker on replicas
        private_file(self.inputs / 'password-eval-a', 'alpha')
        check('live', rows, sql.format('installation'), dict(managed=dict(field='managed', scope='5566'), lanes={
            lane: {kind: dict(field=f'{kind}_{lane}') for kind in ('source', 'journal', 'ledger')} for lane in 'ab'}))
        check('roster', {db: rows[db] for db in LEDGERS[1:]}, sql.format('installation'),
              [dict(lane=k, scope=v) for k, v in scopes.items()])
        check('progress', progress, sql.format('progress'), facts | dict(directory=directory))
        progress['source_b']['directory'] = directory
        with self.assertRaisesRegex(SystemExit, 'invalid progress'):
            check('progress', progress, sql.format('progress'))
        for bad in (dict(db='journal_a'), dict(kind='managed'), dict(sysId='456'), dict(oid=1), dict(oid=True)):
            with patch.dict(rows['journal_b'], bad), self.assertRaises(SystemExit):
                check('live', rows, sql.format('installation'))
        # Even with owner credentials available, never retry a failed or ambiguous read.
        failure = op.subprocess.CalledProcessError(1, 'psql', output=json.dumps(rows['managed']))
        for raw in (failure, '', '{}\n{}', '{"x":0,"x":1}'):
            calls.reset_mock()
            calls.side_effect = [raw]
            if raw is failure:
                self.assertRaises(type(failure), tx.observe)
            else:
                self.assertRaises(ValueError, tx.observe, 'progress')
            calls.assert_called_once()

    def test_known_hosts_aliases(self):
        for file in ['identity', 'known_hosts']:
            (self.state / file).touch(mode=0o600)
        config = {'region': 'us-east-2', 'hosts': {'c1': {'instance_id': 'i-' + '1' * 17},
                                                    'c2': {'instance_id': 'i-' + '2' * 17}}}
        targets = [h['instance_id'] for h in config['hosts'].values()]
        pins = self.state / 'known_hosts'
        for first, second in [(targets[0], targets[0]), (targets[0], targets[1]), ('c1', 'c2')]:
            pins.write_text(f'{first} ssh-ed25519 same\n{second} ssh-ed25519 same\n')
            self.assertRaisesRegex(SystemExit, 'host pins', op.Transport, config, self.state, False)
        pins.write_text(f'{targets[0]} ssh-ed25519 one\n{targets[1]} ssh-ed25519 two\n')
        with patch.dict(config, region='us-east-2\nProxyCommand false'), self.assertRaisesRegex(SystemExit, 'region'):
            op.Transport(config, self.state, False)
        with patch.dict(config['hosts']['c1'], instance_id='*'), self.assertRaisesRegex(SystemExit, 'EC2 target'):
            op.Transport(config, self.state, False)
        transport = op.Transport(config, self.state, False)
        with patch.object(op.subprocess, 'run') as run:
            run.return_value.returncode = 0
            transport.run('c2', 'hydra-fleet-install receive credentials', {'password': 'only-stdin'})
        args = run.call_args.args[0]
        self.assertEqual(args[-2], 'root@' + targets[1])
        self.assertEqual(run.call_args.kwargs['cwd'], self.state)
        self.assertEqual(run.call_args.kwargs['timeout'], 240)
        for option in ('ConnectTimeout=15', 'ControlPath=none', 'StrictHostKeyChecking=yes'):
            self.assertIn(option, args)
        self.assertNotIn('ServerAliveInterval=30', args)
        self.assertIn('ssm start-session --target %h', ' '.join(args))
        self.assertNotIn('only-stdin', str(args))
        self.assertIn('only-stdin', run.call_args.kwargs['input'])


if __name__ == '__main__':
    unittest.main()
