"""Fault injection at the fleet operator's DB, storage and transport boundaries."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import static_operator as op


class FakeRoles:
    inventory = {'hosts': {
        'c1': {'role': 'control'}, 'c2': {'role': 'control'},
        'ea': {'role': 'evaluator', 'lane': 'a'}, 'eb': {'role': 'evaluator', 'lane': 'b'},
        'w1': {'role': 'worker'}, 'w2': {'role': 'worker'},
    }}
    fixture = False
    pins = [["c1", "ssh-ed25519", "control1"]]

    def __init__(self, record, state):
        self.record = record
        self.state = state
        self.owner = '123456789012'
        self.calls = []
        self.alive = []
        self.issued = []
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
        self.balances = {db: {'unfinished': 0, 'held': 0, 'unpaired': 0} for db in ('managed', 'ledger_a', 'ledger_b')}
        self.delivery = {db: {'format': 7, 'invalid': 0, 'tokens': []} for db in op.DELIVERY}
        self.facts = {db: [] for db in op.DATABASES} | {'directory': {}}

    def describe(self, name):
        self.calls.append((name, 'describe'))

    def observe(self, phase='live'):
        if phase == 'fresh' and not self.fresh:
            raise SystemExit('already provisioned')
        if phase in ('journal-a', 'journal-b', 'setup-a', 'setup-b'):
            if self.issued[-1] != phase:
                raise SystemExit('unexpected DB prefix')
            if phase == 'setup-b':
                if self.receipt or any(self.facts.values()):
                    raise SystemExit('expected unused lanes and absence of roster')
                return {'live': True}
            return {'verified': not self.diverged}
        if phase == 'delivery':
            return self.delivery
        if phase == 'balances':
            return self.balances
        if phase == 'progress':
            return self.facts
        if phase in ('roster', 'owner-roster'):
            if not self.receipt:
                raise SystemExit('incomplete roster')
            return self.scopes
        return {'live': True}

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
        if action == 'check-inputs':
            expected = {'credentials', 'config'}
            if self.receipt and self.inventory['hosts'][name]['role'] == 'control':
                expected.add('roster')
                assert payload['roster'] == self.receipt['roster']
            assert set(payload) == expected
            return 'validated'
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
            return json.dumps(self.receipt)
        if action == 'receipt':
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
            target = self.inputs / name
            target.write_text(content)
            target.chmod(0o600)
        self.enterContext(patch.object(op, 'public_key', side_effect=lambda key: key))
        self.io = FakeRoles(self.record, self.state)
        self.operator = op.Operator(self.io, self.state)

    def pending(self):
        self.operator.apply('prepare')
        self.operator.apply('configure')
        self.assertFalse(self.io.alive)
        self.assertRaisesRegex(TimeoutError, 'lost SSH reply', self.operator.apply, 'finalize')
        self.assertTrue(self.operator.started.exists())
        self.assertFalse(self.operator.completed.exists())
        self.assertFalse(self.io.alive)

    def installed(self, *, without=()):
        self.pending()
        self.operator.apply('finalize')
        self.operator.apply('checkpoint')
        self.assertFalse(self.io.alive)
        self.io.calls.clear()
        for name in without:
            (self.inputs / name).unlink()

    def assert_inspections_only(self, *extra, since=0):
        self.assertFalse(self.io.alive)
        self.assertFalse({cmd for _, cmd in self.io.calls[since:]} - {'describe', 'installation', *extra})

    def refuse(self, action, reason, **kwargs):
        self.assertRaisesRegex(SystemExit, reason, self.operator.apply, action, **kwargs)

    def reject_changes(self, attempt, row, **changes):
        for key, value in changes.items():
            with self.subTest(key=key, value=value), patch.dict(row, {key: value}), self.assertRaises(ValueError):
                attempt()

    def lose_preparation(self, stage, action='prepare', *, operator=None):
        self.io.lost = stage
        self.assertRaisesRegex(TimeoutError, stage, (operator or self.operator).apply, action)

    def lose_registration(self):
        register = self.initial_fixture()
        self.ack_lost = True
        with self.assertRaises(TimeoutError):
            register()
        return register

    def reject_host(self, target, *, shared=False, actual=False, version='registration-v2'):
        # Exercise the real inventory comparison on a mixed fleet before any transfer.
        tx = op.Transport.__new__(op.Transport)
        deployment = dict(endpoints={}, writer='w', cache={}, staging={})
        tx.inventory = self.io.inventory | deployment
        if shared:
            tx.inventory['shared_evaluation'] = True

        def reply(name, command):
            self.assertEqual(command, 'hydra-fleet-install describe')
            result = dict(deployment, name=name, host=tx.inventory['hosts'][name])
            mode = actual if name == target else shared
            if mode:
                result['shared_evaluation'] = mode
            if name != target or version is not None:
                result['registration'] = 'registration-v2' if name != target else version
            return json.dumps(result)

        with patch.object(tx, 'run', side_effect=reply) as called, patch.object(self.io, 'describe', tx.describe):
            self.refuse('prepare', target + ': wrong installed host')
        self.assertEqual([c.args[0] for c in called.call_args_list], ['c1'] if target == 'c1' else list(tx.inventory['hosts']))
        self.assertFalse(self.io.calls or self.operator.preparing.exists())

    def test_mixed_evaluator_routing_refused_before_provisioning(self):
        for expected, actual in ((True, False), (False, True), (True, 1)):
            self.reject_host('w2', shared=expected, actual=actual)

    def test_incompatible_role_refused_before_first_transfer(self):
        for target, version in (('c1', None), ('w2', None), ('w2', 'registration-v1')):
            self.reject_host(target, version=version)

    def test_preparation_intent_requires_the_same_stream(self):
        self.lose_preparation('journal-a')
        before = self.io.calls.copy()
        intent = self.operator.preparing
        old = json.loads(intent.read_text())
        old.pop('registration', None)
        intent.write_text(json.dumps(old))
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
        self.assertEqual(json.loads(op.read(self.operator.preparing))['owner'], self.io.owner)
        refuse_changed_owner('resume-prepare')
        self.operator.apply('resume-prepare')
        refuse_changed_owner('configure', 'finalize')
        self.assertRaises(TimeoutError, self.operator.apply, 'finalize')
        refuse_changed_owner('finalize')
        self.operator.apply('finalize')
        self.assertEqual(self.io.calls.count(('c1', 'roster')), 1)

    def test_completed_restore_cannot_rebind_or_lose_the_original_owner(self):
        self.installed()
        before = self.operator.progress.read_bytes()
        intent = self.operator.preparing
        original = op.decode(op.read(intent))
        with patch.object(self.io, 'owner', '000000000000'):
            for action in ('activate', 'checkpoint', 'verify', 'restore-controllers', 'reinstall'):
                self.refuse(action, 'changed preparation')
        with patch.object(self.io, 'owner', None):
            self.refuse('verify', 'missing VM owner')
        intent.write_text(json.dumps({k: v for k, v in original.items() if k != 'owner'}))
        self.refuse('verify', 'changed preparation')
        intent.unlink()
        self.refuse('restore-services', 'missing original preparation')
        self.assertEqual(self.operator.progress.read_bytes(), before)
        self.assert_inspections_only()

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
            self.operator.apply('restore-controllers')
        self.assertEqual(self.io.alive, ['c1', 'c2'])

    def test_fixture_has_no_cloud_owner(self):
        self.io.fixture = True
        del self.io.owner
        (self.inputs / 'garage').touch(mode=0o600)
        (self.inputs / 'garage').write_text('fixture')
        self.io.lose_roster = False
        self.operator.apply('prepare')
        self.assertNotIn('owner', json.loads(op.read(self.operator.preparing)))
        self.operator.apply('finalize')
        self.assertEqual(json.loads(op.read(self.operator.completed)), dict(record=self.record, roster=self.io.scopes))
        self.assertNotIn(('c1', 'receipt'), self.io.calls)
        self.operator.apply('checkpoint')
        self.operator.apply('activate')

    def test_all_four_replies_lost_with_receipts(self):
        for i, stage in enumerate(self.operator.steps):
            attempt = op.Operator(self.io, self.state)
            self.lose_preparation(stage, 'resume-prepare' if i else 'prepare', operator=attempt)
            self.refuse('prepare', 'operator state exists')
            self.assertFalse(self.io.alive or self.operator.pending.exists())
        self.operator.apply('resume-prepare')
        self.assertEqual(json.loads(op.read(self.operator.pending)), self.record)
        self.assertEqual(self.io.issued, list(self.operator.steps))
        self.assertEqual(sum(action == 'credentials' for _, action in self.io.calls), len(self.io.inventory['hosts']))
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
        operator = op.Operator(self.io, self.state)
        operator.apply('resume-prepare')
        self.assertEqual([(host, verb) for host, verb in self.io.calls if verb.startswith('journal')],
                         [('ea', 'journal'), ('ea', 'journal-receipt'), ('eb', 'journal')])
        self.assertEqual(self.io.issued, list(operator.steps))
        operator.apply('configure')
        self.assertRaisesRegex(TimeoutError, 'lost SSH reply', operator.apply, 'finalize')
        operator.apply('finalize')
        operator.apply('checkpoint')
        self.assertFalse(self.io.alive)
        services = ['ea', 'eb', 'replica-a', 'replica-b', 'c1', 'c2']
        for action in ('activate', 'restore-services'):
            self.io.calls.clear()
            self.io.alive.clear()
            operator.apply(action)
            self.assertEqual(self.io.alive, services)
        for verb in ('files', 'check-inputs', 'credentials', 'config'):
            self.assertCountEqual([host for host, op in self.io.calls if op == verb], services, verb)

    def test_uncertain_journal_never_replayed(self):
        self.lose_preparation('journal-a')
        self.io.saved.clear()
        self.refuse('resume-prepare', 'no durable host receipt')
        self.assertEqual(self.io.issued, ['journal-a'])
        self.assertFalse(self.operator.pending.exists() or self.io.alive)

    def test_first_group_rechecked_before_attachment(self):
        self.lose_preparation('setup-a')
        self.io.diverged = True
        self.refuse('resume-prepare', 'binding mismatch')
        self.io.diverged = False
        with patch.object(self.io, 'pins', [['replacement']]), self.assertRaisesRegex(SystemExit, 'changed preparation'):
            self.operator.apply('resume-prepare')
        with patch.dict(self.io.saved, {'journal-a': 'hydra-journal-v1:' + 'c' * 64}):
            self.refuse('resume-prepare', 'earlier receipt')
        self.operator.steps['setup-a'].unlink()
        self.refuse('resume-prepare', 'unexpected DB prefix')
        self.assertEqual(self.io.issued, ['journal-a', 'journal-b', 'setup-a'])
        self.assertFalse(self.operator.pending.exists() or self.io.alive)

    def test_lost_reply_uses_only_final_receipt(self):
        self.pending()
        op.Operator(self.io, self.state).apply('finalize')
        self.assertEqual(self.io.calls.count(('c1', 'roster')), 1)
        self.assertEqual(self.io.calls.count(('c1', 'receipt')), 1)
        self.assertFalse(self.io.alive)
        self.operator.apply('checkpoint')
        self.operator.apply('activate')
        self.assertEqual(self.io.alive, ['ea', 'eb', 'c1', 'c2'])
        self.operator.apply('reinstall')
        self.assertEqual(self.io.calls.count(('c1', 'roster')), 1)
        self.assertNotIn('w1', self.io.alive)

    def test_successful_writer_reply_still_needs_independent_scopes(self):
        self.io.lose_roster = False
        self.operator.apply('prepare')
        observe = self.io.observe

        def changed(phase):
            if phase == 'owner-roster':
                self.assertIsNotNone(self.io.receipt)
                return [self.io.scopes[0], dict(lane='b', scope='cc')]
            return observe(phase)

        with patch.object(self.io, 'observe', side_effect=changed):
            self.refuse('finalize', 'roster checkpoint mismatch')
        self.assertTrue(self.operator.started.exists())
        self.assertFalse(self.operator.completed.exists())
        self.operator.apply('finalize')
        self.assertEqual(self.io.calls.count(('c1', 'roster')), 1)
        self.assertEqual(self.io.calls.count(('c1', 'receipt')), 1)
        self.assertEqual(json.loads(op.read(self.operator.completed)), self.io.receipt)

    def test_lost_reply_never_adopts_new_scopes_before_or_after_completion(self):
        self.shared_record()
        self.pending()
        a, b = self.io.scopes
        before = len(self.io.calls)
        original = self.operator.progress.read_bytes()
        for action in ('finalize', 'checkpoint', 'verify', 'restore-controllers'):
            if action == 'checkpoint':
                self.operator.apply('finalize')
                self.assertEqual(json.loads(op.read(self.operator.completed)), dict(record=self.record, roster=[a, b]))
            for scopes in (None, [], [a], [b, a], [a, dict(b, scope='')], [dict(a, scope='cc'), b],
                           [dict(a, scope=b['scope']), dict(b, scope=a['scope'])]):
                with self.subTest(action=action, scopes=scopes), patch.object(self.io, 'scopes', scopes):
                    self.refuse(action, 'invalid roster scopes|roster checkpoint mismatch')
                    self.assertEqual(self.operator.completed.exists(), action != 'finalize')
            self.assertEqual(self.operator.progress.read_bytes(), original)
        self.assert_inspections_only('receipt', since=before)
        self.assertEqual(self.io.calls.count(('c1', 'roster')), 1)
        self.operator.apply('checkpoint')
        self.operator.apply('verify')

    def test_installation_validity_does_not_imply_release(self):
        self.installed()
        frozen = self.operator.progress.read_bytes()
        self.operator.apply('verify-released', renderer='c2')
        for db, count in self.io.balances.items():
            for field in count:
                count[field] = 2
                self.operator.apply('verify')
                self.refuse('verify-released', 'outstanding ledger obligations: .*' + db)
                count[field] = 0
        self.assert_inspections_only()
        self.assertEqual(self.operator.progress.read_bytes(), frozen)

    def test_no_false_zero_from_incomplete_or_malformed_balances(self):
        self.installed()
        original = self.io.balances.pop('ledger_b')
        for value in (None, {}, *[dict(original, held=x) for x in (-1, False, '0', 0.0, None)], dict(original, extra=0)):
            if value is not None:
                self.io.balances['ledger_b'] = value
            self.refuse('verify-released', 'incomplete or invalid ledger balances')
        self.io.balances['ledger_b'] = original
        self.io.facts['ledger_b'] = ['b' * 64]
        self.operator.apply('checkpoint')
        self.io.facts['ledger_b'] = []
        self.refuse('verify-released', 'progress regressed: ledger_b')

    def installed_delivery(self):
        self.installed()
        return {db: row['tokens'] for db, row in self.io.delivery.items()}

    def test_settlement_matches_each_accepted_registration_once_across_all_ledgers(self):
        rows = self.installed_delivery()
        frozen = self.operator.progress.read_bytes()
        self.operator.apply('verify-settled', renderer='c2')
        a, b, other = [n * 64 for n in 'abc']
        first, second = '1' * 64, '2' * 64
        left, right = '5' * 64, '6' * 64
        prefix_a, prefix_b = 'd' * 64, 'e' * 64
        source_b = [b, second, None, None, second]
        ledger_b = [b, second, right, prefix_b, None]
        rows['source_a'].append([a, first, None, None, first])
        rows['source_b'].append(source_b)
        self.operator.apply('verify-released')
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
                self.assertRaises(SystemExit, self.operator.apply, 'verify-settled')
        # Duplicate an invocation across sources, with otherwise matching ledgers.
        source_b[0] = ledger_b[0] = a
        with patch.dict(self.io.delivery['managed'], tokens=[ca]):
            self.refuse('verify-settled', 'overlapping invocation ranges')
        source_b[0] = ledger_b[0] = b
        rows['journal_a'].append([a, None, None, prefix_a, [0, True, 2, first]])
        rows['journal_b'].append([b, None, None, prefix_b, [0, True, 2, second]])
        self.refuse('verify-settled', 'unwitnessed trigger registrations: source_a')
        self.assertEqual(self.operator.progress.read_bytes(), frozen)
        self.io.facts.update(source_a=['7' * 64], source_b=['8' * 64])
        self.operator.apply('checkpoint')
        frozen = self.operator.progress.read_bytes()
        self.operator.apply('verify-settled')
        # Our latest backup predates evaluation, but not registration.
        # Loss or a changed prefix in just the journal must still refuse.
        for stale in ([], [[a, None, None, prefix_b, [0, True, 2, second]]], [[other, None, None, prefix_a, [0, True, 2, first]]]):
            with patch.dict(self.io.delivery['journal_a'], tokens=stale):
                self.operator.apply('verify-released')
                self.refuse('verify-settled', 'sealed journal and successful evaluations differ: a')
        self.operator.apply('verify-settled')
        with patch.dict(self.io.facts, source_a=['9' * 64]):
            self.refuse('verify-settled', 'progress regressed: source_a')
        self.io.balances['ledger_b']['held'] = 2
        self.refuse('verify-settled', 'outstanding ledger obligations: .*ledger_b')
        self.assert_inspections_only()
        self.assertEqual(self.operator.progress.read_bytes(), frozen)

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
        with self.assertRaises(SystemExit):
            op.journal_routes(self.record)

    def test_delivery_uses_the_verified_capsule_not_a_later_progress_file(self):
        self.shared_record()
        self.installed()
        self.operator.require_delivery()  # distributed capacity shrinks use this pair directly
        completed = op.decode(op.read(self.operator.completed))
        replica = op.Operator(self.io, self.state)
        replica.check_progress(completed)
        self.assertRaisesRegex(SystemExit, 'verified installation', replica.require_delivery)
        facts = dict(self.io.facts, ledger_b=['b' * 64])
        changed = op.progress_witness(completed, facts)
        original = op.decode(op.read(self.operator.progress))
        for replacement in [dict(original, facts=facts), changed]:
            op.publish(self.operator.progress, replacement, advance=True)
            self.assertRaisesRegex(SystemExit, 'changed progress witness', self.operator.require_delivery)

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
        self.operator.apply('checkpoint')
        self.operator.apply('verify-settled', renderer='c2')
        # A complete, sealed, legacy-shaped split must not pass as shared.
        primary, recovery = rows['journal_a'], rows['journal_b']
        recovery.append(primary.pop())
        self.refuse('verify-settled', 'sealed journal .* differ: b')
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
            self.operator.apply('checkpoint')
            self.operator.apply('verify-settled')
        # Both grants and child pins still match; only B's physical slots
        # have been swapped to the old routing.
        primary[1], recovery[1] = recovery[1], primary[1]
        self.refuse('verify-settled', 'sealed journal .* differ: b')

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
        self.operator.apply('checkpoint')
        self.refuse('verify-settled', 'unwitnessed evaluator retirement')
        self.io.facts['ledger_b'] = [retirement]
        self.operator.apply('checkpoint')
        self.operator.apply('verify-settled')
        # The shared layout is equally invalid for this legacy installation.
        primary[0], recovery[0] = replacement, original
        self.refuse('verify-settled', 'sealed journal .* differ: b')
        primary[0], recovery[0] = original, replacement
        for target, index, wrong in ((transfer, 0, late), (transfer, 1, 'journal-quiescent'), (transfer, 3, late),
                                     (original, 3, late), (original[4], 0, 1), (original[4], 1, True),
                                     (original[4], 2, 2), (original[4], 3, late), (replacement, 3, late),
                                     (replacement[4], 0, 0), (replacement[4], 1, False), (replacement[4], 2, 1)):
            prior, target[index] = target[index], wrong
            with self.subTest(target=target, index=index, wrong=wrong):
                self.assertRaises(SystemExit, self.operator.apply, 'verify-settled')
            target[index] = prior
        with patch.dict(self.io.delivery['journal_a'], tokens=[]):
            self.refuse('verify-settled', 'sealed journal .* differ: b')
        original[3:] = [late, [0, True, 2, prefix]]
        self.refuse('verify-settled', 'sealed journal .* differ: b')
        transfer[1] = 'journal-quiescent'
        transfer[3] = '9' * 64
        self.io.facts['ledger_b'].append(transfer[3])
        self.refuse('verify-settled', 'unwitnessed evaluator retirement')
        self.operator.apply('checkpoint')
        self.operator.apply('verify-settled')
        for target in (original[4], replacement):
            saved, target[3] = target[3], late
            self.refuse('verify-settled', 'sealed journal .* differ: b')
            target[3] = saved
        self.operator.apply('verify-settled')
        self.io.facts['ledger_b'] = []
        self.refuse('verify', 'progress regressed: ledger_b')

    def test_settlement_requires_complete_delivery_observations(self):
        self.installed()
        for db in op.DELIVERY:
            empty = self.io.delivery.pop(db)
            self.refuse('verify-settled', 'incomplete delivery evidence')
            for bad in (None, {}, dict(invalid=0, tokens=[]), *(dict(empty, format=v) for v in (*range(1, 7), 7.0)),
                        dict(empty, invalid=1), dict(empty, invalid=False),
                        dict(empty, tokens=''), dict(empty, tokens=['x']), dict(empty, tokens=[None])):
                self.io.delivery[db] = bad
                self.refuse('verify-settled', 'invalid or unsuccessful delivery evidence: ' + db)
            self.io.delivery[db] = empty

    def test_no_ingress_before_initial_progress_floor(self):
        self.pending()
        self.operator.apply('finalize')
        self.assertFalse(self.io.alive)
        self.io.calls.clear()
        for action in ('activate', 'reinstall', 'restore-controllers', 'restore-services'):
            self.refuse(action, 'missing progress witness')
        self.io.facts['source_a'] = ['b' * 64]
        seed = self.operator.progress.read_bytes()
        self.refuse('checkpoint', 'missing progress witness')
        self.assert_inspections_only()
        self.assertEqual(self.operator.progress.read_bytes(), seed)

    def test_original_provisioner_required_until_completion(self):
        self.operator.apply('prepare')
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
        self.assertFalse(self.operator.started.exists() or self.operator.progress.exists())
        self.assertRaises(TimeoutError, self.operator.apply, 'finalize')
        with patch.object(self.io, 'pins', [['replacement']]):
            self.refuse('finalize', 'changed preparation')
        self.operator.apply('finalize')
        self.operator.apply('checkpoint')
        with patch.object(self.io, 'pins', [['replacement']]), patch.dict(self.io.saved, clear=True):
            self.operator.apply('restore-controllers')
        self.assertEqual(self.io.alive, ['c1', 'c2'])

    def test_existing_work_before_first_roster_write(self):
        self.operator.apply('prepare')
        self.io.calls.clear()
        self.io.facts['managed'] = ['unexpected enrollment']
        for action in ('configure', 'finalize'):
            self.refuse(action, 'unused lanes')
        self.assert_inspections_only()
        self.assertFalse(self.operator.started.exists())

    def test_stale_backup_cannot_repeat_partial_installation(self):
        self.pending()
        self.operator.started.unlink()  # backup from just before roster DDL
        self.io.calls.clear()
        for action in ('finalize', 'configure'):
            self.refuse(action, 'absence of roster')
        self.assert_inspections_only()
        self.assertFalse(self.operator.started.exists())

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
        self.assertEqual(self.io.calls.count(('c1', 'roster')), 1)
        self.assertFalse(self.operator.completed.exists())

    def test_explicit_surviving_renderer(self):
        self.pending()
        self.operator.apply('finalize')
        self.io.calls.clear()
        for action, renderer in [('verify', 'w1'), ('checkpoint', 'ea'), ('prepare', 'c2'), ('finalize', 'c2')]:
            self.refuse(action, 'pinned controller', renderer=renderer)
        self.assertFalse(self.io.calls)
        for action in ('checkpoint', 'verify'):
            self.operator.apply(action, renderer='c2')
        self.assertEqual(self.io.calls, [('c2', 'describe'), ('c2', 'installation')] * 2)
        self.assertEqual(self.operator.primary, 'c1')

    def admission_fixture(self):
        self.installed()
        instance = 'i-' + 'a' * 17
        self.io.inventory = dict(self.io.inventory, region='us-east-2',
                                 endpoints={'workers': {'one': dict(host='w1', port=9999)}},
                                 hosts=self.io.inventory['hosts'] | {'w1': dict(role='worker', slot='one', instance_id=instance)})
        self.operator = op.Operator(self.io, self.state)
        self.account = self.state / 'expected-account'
        self.account.write_text('123456789012')
        self.account.chmod(0o600)
        self.actor = 'a' * 32
        self.ids = None
        common = dict(pool='p', history='h', scope='s', wireHistory='w')
        self.observation = dict(claimant='19', host='w1', port=9999, held=False, live=self.actor,
                                admitted=self.actor, directoryWorker=self.actor, action='keepServing',
                                directoryMatches=True, directoryRevision=1, routeReachable=True,
                                directoryDraining=False, drainRequested=False)
        self.other = dict(claimant='20', host='w2', live='b' * 32, admitted='b' * 32,
                          directoryWorker='b' * 32, directoryMatches=True)
        self.report = dict(common, status='ok', mode='inspect', members=[self.observation, self.other])
        self.actual = {'worker.json': dict(common, claimants=['19', '20'], claimant='19', port=9999)}
        self.expected = self.actual.copy()
        run = self.io.run
        self.identity_events = []

        def command(name, cmd, data=None):
            if cmd == 'hydra-fleet-plan expected':
                self.assertEqual(name, 'c2')
                self.assertEqual(data['names'], ['w1'])
                return json.dumps({'w1': self.expected})
            if cmd == 'hydra-fleet-plan files':
                self.assertEqual(name, 'w1')
                return json.dumps(self.actual)
            if cmd.startswith('systemctl is-active --quiet hydra-worker && systemctl show -p InvocationID'):
                self.assertEqual(name, 'w1')
                self.identity_events.append(name)
                return self.actor if self.ids is None else next(self.ids)
            if cmd.startswith('hydra-scheduler-postgres inspect-managed-host-group '):
                self.assertEqual(name, 'c2')
                self.identity_events.append(name)
                return json.dumps(self.report)
            self.assertEqual(cmd, 'hydra-fleet-plan installation')
            return run(name, cmd, data)

        self.io.run = command
        def inspect():
            account, model, _ = self.operator.worker_context('w1', 'c2')
            return self.operator.capture_admissions({'w1': model}, 'c2', account)['w1']

        return inspect

    def initial_fixture(self):
        self.inspect_admission = self.admission_fixture()
        for m in self.report['members']:
            m.update(admitted=None, live=None, directoryWorker=None, directoryRevision=0, expectedWorker=None, generation=0,
                     action='waitClosed', held=False, routeReachable=True, directoryMatches=False,
                     directoryDraining=False, drainRequested=False)
        self.registrations = []
        self.other['port'] = 9998
        self.policy = dict(allowReopen=False, members=[dict(claimant=m['claimant'], host=m['host'], port=m['port'])
                                                     for m in self.report['members']])
        self.group = self.policy.copy()
        self.actual_worker = self.actual['worker.json'].copy()
        self.reply = dict(status='registered', pool='p', history='h', claimant='19', admitted=self.actor,
                          directoryUpdated=False, directoryRevision=0, reopened=True, elected=True, epoch=1)
        self.busy = self.ack_lost = self.still_closed = False
        run = self.io.run

        def command(name, cmd, data=None):
            if cmd == 'cat /run/hydra-fleet/worker.json':
                self.assertEqual(name, 'w1')
                return json.dumps(self.actual_worker)
            if cmd == 'hydra-fleet-plan files' and name == 'c2':
                return json.dumps({'host-group.json': self.policy})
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
                self.assertTrue((self.state / 'register-19.json').is_file())
                self.registrations.append(cmd)
                if not self.still_closed:
                    self.observation.update(admitted=self.actor, live=self.actor, action='advertise')
                if self.ack_lost:
                    raise TimeoutError('registration reply lost')
                return json.dumps(self.reply)
            return run(name, cmd, data)

        self.io.run = command
        return lambda: self.operator.register_initial('w1', 'c2', self.actor)

    def test_initial_registration_never_advertises(self):
        register = self.initial_fixture()
        for issued in (True, False):
            self.assertEqual(register(), dict(instanceId='i-' + 'a' * 17, region='us-east-2', account='123456789012',
                                              claimant='19', invocation=self.actor, issued=issued,
                                              status='awaiting-advertisement'))
        self.assertEqual(len(self.registrations), 1)
        self.assertEqual(self.identity_events, ['w1', 'c2', 'w1'] * 3)
        self.assertFalse(self.io.alive)
        # A registered gate is not yet positive admission evidence.
        with self.assertRaises(ValueError):
            self.inspect_admission()

    def test_new_provider_uses_original_registration_intents(self):
        self.io.owner = 'my-project'
        self.io.inventory = dict(self.io.inventory, provider='gcp', account='my-project')
        register = self.initial_fixture()
        self.io.inventory.update(region='us-east1', image='projects/demo-image/global/images/nixos')
        worker = self.io.inventory['hosts']['w1']
        worker.update(instance_id='987654321', az='us-east1-b', ip='10.10.1.34', root_volume='disk-1', resource='vm-1')
        with self.assertRaisesRegex(SystemExit, 'wrong expected VM owner'):
            register()
        self.assertFalse(self.registrations)
        self.account.write_text('other-project')
        with (patch.object(self.io, 'owner', 'other-project'), patch.dict(self.io.inventory, account='other-project'),
              self.assertRaisesRegex(SystemExit, 'changed preparation')):
            register()
        self.account.write_text('my-project')
        self.io.instance = lambda name: 'running'
        with patch.object(self.io, 'instance', return_value='stopped'), self.assertRaisesRegex(SystemExit, 'VM unavailable'):
            register()
        self.assertFalse(self.registrations)
        self.assertTrue(register()['issued'])
        self.assertFalse(register()['issued'])
        with patch.dict(worker, instance_id='987654322'), self.assertRaisesRegex(SystemExit, 'incompatible registration'):
            register()
        self.assertEqual(len(self.registrations), 1)

    def test_initial_registration_lost_ack_and_replacement(self):
        register = self.lose_registration()
        with patch.dict(self.observation, {'admitted': 'b' * 32}):
            with self.assertRaisesRegex(ValueError, 'different'):
                register()
        self.assertIs(register()['issued'], False)
        self.assertEqual(len(self.registrations), 1)

    def test_first_registration_never_reopens_after_a_lost_reply(self):
        register = self.lose_registration()
        with patch.object(self.io, 'pins', [['new pin']]), self.assertRaisesRegex(SystemExit, 'incompatible registration'):
            register()
        with patch.dict(self.observation, dict(admitted=None, live=None, action='waitClosed')):
            with self.assertRaisesRegex(SystemExit, 'closed gate'):
                register()
        self.assertEqual(len(self.registrations), 1)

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
                with self.assertRaisesRegex(SystemExit, 'incompatible registration|inspected routes'):
                    register()
                self.assertFalse((self.state / 'register-19.json').exists())
                self.assertEqual(peer.read_bytes(), original)
                self.assertFalse(self.registrations)
        self.assertTrue(register()['issued'])
        self.assertFalse(register()['issued'])
        self.assertEqual(peer.read_bytes(), original)
        self.assertEqual(len(self.registrations), 1)

    def test_unwitnessed_gate_does_not_authorize_new_registration(self):
        register = self.initial_fixture()
        for target, token in [(self.observation, self.actor), (self.other, 'b' * 32)]:
            with patch.dict(target, dict(admitted=token, live=token, action='advertise')):
                with self.assertRaisesRegex(SystemExit, 'missing or incompatible'):
                    register()
        with patch.object(op, 'publish', side_effect=OSError('storage failure')), self.assertRaises(OSError):
            register()
        self.assertFalse(self.registrations)

    def test_first_registration_refuses_changed_or_nonempty_state(self):
        register = self.initial_fixture()
        self.reject_changes(register, self.observation, held=True, live=self.actor, action='advertise',
                            directoryRevision=False, expectedWorker='b' * 32, host='w2', port=1,
                            drainRequested=True, routeReachable=False, admitted='b' * 32)
        self.reject_changes(register, self.other, held=True, generation=1, directoryRevision=1,
                            directoryWorker=self.actor, live=self.actor)
        with patch.dict(self.group, {'allowReopen': True}), self.assertRaisesRegex(SystemExit, 'controller policy'):
            register()
        with patch.dict(self.actual_worker, {'scope': 'foreign'}), self.assertRaisesRegex(SystemExit, 'configuration'):
            register()
        with patch.dict(self.io.facts, {'source_b': ['b' * 64]}), self.assertRaisesRegex(SystemExit, 'fresh'):
            register()
        with patch.object(self, 'busy', True), self.assertRaisesRegex(SystemExit, 'not quiescent'):
            register()
        for invalid in (None, 'a' * 32 + ' ', 'a' * 31, 'b' * 32):
            with self.assertRaises(SystemExit):
                self.operator.register_initial('w1', 'c2', invalid)
        self.ids = iter((self.actor, 'c' * 32))
        with self.assertRaisesRegex(SystemExit, 'worker restarted'):
            register()
        self.assertFalse(self.registrations)

    def test_first_registration_rejects_prepinned_or_reopening_template(self):
        register = self.initial_fixture()
        for field in ({'expectedWorker': 'b' * 32}, {'expectedWorker': self.actor}):
            with patch.dict(self.policy['members'][0], field), self.assertRaisesRegex(SystemExit, 'first registration'):
                register()
        with patch.dict(self.policy, {'allowReopen': True}), self.assertRaisesRegex(SystemExit, 'reopening disabled'):
            register()
        self.assertFalse(self.registrations)
        self.assertFalse((self.state / 'register-19.json').exists())

    def test_first_registration_receipt_validation(self):
        register = self.initial_fixture()
        for change in [{'elected': False}, {'epoch': True}, {'epoch': 0}, {'admitted': 'b' * 32}, {'claimant': '20'},
                       {'directoryUpdated': True}, {'history': 'foreign'}, {'reopened': False}, {'directoryRevision': False}]:
            with self.subTest(change=change), self.assertRaisesRegex(SystemExit, 'receipt'):
                op.registration_receipt(self.reply | change, self.actual_worker, self.actor)
        self.reply.update(elected=False)
        with self.assertRaisesRegex(SystemExit, 'receipt'):
            register()
        self.assertEqual(len(self.registrations), 1)

    def test_first_registration_valid_receipt_without_live_confirmation(self):
        register = self.initial_fixture()
        self.still_closed = True
        for _ in range(2):
            with self.assertRaisesRegex(SystemExit, 'intent with a closed gate'):
                register()
        self.assertEqual(len(self.registrations), 1)

    def test_first_registration_actor_changed_after_receipt(self):
        register = self.initial_fixture()
        self.ids = iter((self.actor, self.actor, self.actor, 'b' * 32))
        with self.assertRaisesRegex(SystemExit, 'worker restarted'):
            register()

    def test_read_only_admission(self):
        inspect = self.admission_fixture()
        before = {p: p.read_bytes() for p in self.state.rglob('*') if p.is_file()}
        self.assertEqual(inspect(), dict(instanceId='i-' + 'a' * 17, region='us-east-2', account='123456789012',
                                        claimant='19', invocation=self.actor, admission=self.report))
        self.assertEqual(self.io.calls, [('c2', 'describe'), ('w1', 'describe'), ('c2', 'installation')])
        self.assertEqual(self.identity_events, ['w1', 'c2', 'w1'])
        self.assertEqual({p: p.read_bytes() for p in self.state.rglob('*') if p.is_file()}, before)
        self.assertFalse(self.io.alive)

    def test_admission_requires_verified_operator_and_stable_actor(self):
        inspect = self.admission_fixture()
        for worker in (None, 'ea', 'c1'):
            with self.assertRaisesRegex(SystemExit, 'select an EC2 worker'):
                self.operator.worker_context(worker, 'c2')
        self.io.fixture = True
        with self.assertRaisesRegex(SystemExit, 'select an EC2 worker'):
            inspect()
        self.io.fixture = False
        self.account.chmod(0o644)
        with self.assertRaisesRegex(SystemExit, 'private'):
            inspect()
        self.account.chmod(0o600)
        for invalid in ('123456789012\n', '1' * 11, '０' * 12):
            self.account.write_text(invalid)
            with self.assertRaisesRegex(SystemExit, 'invalid expected owner'):
                inspect()
        self.account.write_text('123456789012')
        self.assertFalse(self.io.calls)
        with patch.dict(self.actual, {'worker.json': {}}):
            with self.assertRaisesRegex(SystemExit, 'projection disagrees'):
                inspect()
        self.assertEqual(self.identity_events, [])
        self.ids = iter((self.actor, 'f' * 32))
        with self.assertRaisesRegex(SystemExit, 'worker restarted'):
            inspect()
        self.operator.progress.unlink()
        with self.assertRaisesRegex(SystemExit, 'missing progress witness'):
            inspect()

    def test_admission_with_indeterminate_peer_directory_route(self):
        inspect = self.admission_fixture()
        # The peer's configured address differs, but its stored address is
        # hidden: directoryMatches=false can mean that it advertises w1.
        self.other.update(directoryMatches=False)
        with self.assertRaisesRegex(ValueError, 'peer directory route'):
            inspect()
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
        self.operator.apply('preflight')
        self.assertEqual([h for h, cmd in self.io.calls if cmd == 'files'], sorted(self.io.inventory['hosts']))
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
        self.operator.apply('reinstall')
        first = next(i for i, (_, cmd) in enumerate(self.io.calls) if cmd == 'credentials')
        self.assertEqual(sum(cmd == 'files' for _, cmd in self.io.calls[:first]), 6)
        self.assertEqual([h for h, cmd in self.io.calls[:first] if cmd == 'check-inputs'],
                         sorted(self.io.inventory['hosts']))
        self.assertEqual(self.io.alive, ['ea', 'eb', 'c1', 'c2'])

    def test_restore_services_without_worker_authority(self):
        self.installed(without=('artifacts', 'password-worker'))
        self.io.facts['source_a'].append('1' * 64)
        self.operator.apply('checkpoint')
        with patch.dict(self.io.facts, source_a=[]):
            self.refuse('restore-services', 'progress regressed')
            self.refuse('reinstall', 'missing artifact signing key')
            self.assert_inspections_only()
        self.operator.apply('restore-services')
        self.assertEqual(self.io.alive, ['ea', 'eb', 'c1', 'c2'])
        self.assertEqual({n for n, _ in self.io.calls}, {'ea', 'eb', 'c1', 'c2'})
        self.assertFalse(any(cmd in ('journal', 'roster', 'setup') for _, cmd in self.io.calls))

    def test_incomplete_role_probe_prevents_credentials_and_first_intent(self):
        run = self.io.run
        probes = {}

        def interrupted(name, command, payload=None):
            if command == 'hydra-fleet-install check-inputs':
                probes[name] = payload
                if name == 'w2':
                    return ''
            return run(name, command, payload)

        with patch.object(self.io, 'run', side_effect=interrupted):
            self.refuse('prepare', 'w2: invalid host input check')
        self.assertFalse(self.operator.preparing.exists())
        self.assertFalse(self.io.issued or self.io.alive)
        self.assertEqual(probes, {name: dict(credentials=files, config=None)
                                  for name, files in self.operator.inputs(self.io.inventory['hosts'])[1].items()})
        self.assertTrue(all(c in ('describe', 'validKeys', 'check-inputs') for _, c in self.io.calls))

    def test_stale_service_password_does_not_partially_restore_earlier_roles(self):
        self.installed(without=('artifacts', 'password-worker'))
        # Blank machines each check their own credentials on first receipt.
        # A correct observer password doesn't vouch for any of these logins.
        before = self.operator.progress.read_bytes()
        installed = []
        (self.inputs / 'password-eval-b').write_text('stale-backup')
        run = self.io.run

        def guarded(name, command, payload=None):
            if command in ('hydra-fleet-install receive credentials', 'hydra-fleet-install check-inputs'):
                files = payload.get('credentials', payload)
                if files['password'] == 'stale-backup':
                    raise SystemExit('role login failed: eb')
                if command.endswith('receive credentials'):
                    installed.append(name)
            return run(name, command, payload)

        with patch.object(self.io, 'run', side_effect=guarded):
            self.refuse('restore-services', 'role login failed')
            self.assertEqual(installed, [], 'partial restore of an invalid backup')
            self.assertEqual(before, self.operator.progress.read_bytes())
            self.assertFalse(self.io.alive)
            (self.inputs / 'password-eval-b').write_text('beta')
            self.operator.apply('restore-services')
            self.assertEqual(installed, ['c1', 'c2', 'ea', 'eb'])

    def test_restore_preflight_before_remote_writes(self):
        self.installed(without=('artifacts', 'password-worker', 'password-eval-a', 'password-eval-b'))
        with patch.object(self.io, 'scopes', self.io.scopes[::-1]):
            self.refuse('restore-controllers', 'roster')
            self.assert_inspections_only()
        run = self.io.run

        def wrong_scope(name, command, request=None):
            if name == 'c2' and command.endswith('check-inputs'):
                self.assertEqual(request['roster'], self.io.scopes)
                raise SystemExit('live roster scope mismatch: ledger_b')
            return run(name, command, request)

        with patch.object(self.io, 'run', wrong_scope):
            self.refuse('restore-controllers', 'roster scope mismatch')
        self.assert_inspections_only('files', 'check-inputs')
        self.operator.apply('restore-controllers')
        self.assertEqual(self.io.alive, ['c1', 'c2'])
        self.assertEqual({n for n, _ in self.io.calls}, {'c1', 'c2'})
        self.assertFalse(any(c in ('roster', 'provision', 'journal') for _, c in self.io.calls))

    def test_restore_refuses_ambiguous_backup_documents(self):
        self.installed()
        before = self.operator.progress.read_bytes()
        for file, name in [(self.operator.completed, 'history'), (self.state / 'public.json', 'artifact')]:
            original = file.read_text()
            field = json.dumps(name) + ':'
            self.assertEqual(original.count(field), 1)
            with self.subTest(file=file.name):
                file.write_text(original.replace(field, field + ' "other", ' + field))
                self.assertRaisesRegex(ValueError, 'ambiguous JSON key', self.operator.apply, 'restore-controllers')
                self.assert_inspections_only()
                self.assertEqual(self.operator.progress.read_bytes(), before)
            file.write_text(original)
        self.operator.apply('restore-controllers')
        self.assertEqual(self.io.alive, ['c1', 'c2'])

    def test_registration_requires_exact_controller_json_types(self):
        register = self.initial_fixture()
        self.group['allowReopen'] = 0
        with self.assertRaisesRegex(SystemExit, 'controller policy differs'):
            register()
        self.assertFalse(self.registrations)
        self.assertFalse((self.state / 'register-19.json').exists())
        self.group['allowReopen'] = False
        self.assertTrue(register()['issued'])

    def test_prepare_refuses_wrong_intent_format_type(self):
        self.lose_preparation('journal-a')
        intent = self.operator.preparing
        original = intent.read_text()
        for version in (True, 1.0):
            with self.subTest(format=version):
                intent.write_text(json.dumps(dict(json.loads(original), format=version)))
                self.refuse('resume-prepare', 'changed preparation')
                self.assertEqual(self.io.issued, ['journal-a'])
        intent.write_text(original)
        self.operator.apply('resume-prepare')
        self.assertEqual(self.io.issued, ['journal-a', 'journal-b', 'setup-a', 'setup-b'])

    def assert_progress_regression(self, subject, floor):
        for action in ('checkpoint', 'verify', 'restore-controllers', 'restore-services', 'activate', 'reinstall'):
            self.refuse(action, 'progress regressed: ' + subject)
        self.assertEqual(self.operator.progress.read_bytes(), floor)
        self.assert_inspections_only()

    def test_rollback_and_divergent_facts_before_any_transfer(self):
        self.pending()
        self.operator.apply('finalize')
        self.io.alive.clear()
        self.refuse('restore-controllers', 'missing progress witness')
        self.operator.apply('checkpoint')
        for db in op.DATABASES:
            self.io.facts[db] = ['a' * 64]
        self.operator.apply('checkpoint')
        floor = self.operator.progress.read_bytes()
        self.io.calls.clear()
        for db in op.DATABASES:
            for missing in ([], ['b' * 64]):
                with self.subTest(db=db, missing=missing), patch.dict(self.io.facts, {db: missing}):
                    self.assert_progress_regression(db, floor)
            self.io.facts[db].append('c' * 64)
        self.operator.apply('verify')
        self.operator.apply('checkpoint')
        self.assertNotEqual(self.operator.progress.read_bytes(), floor)
        self.operator.apply('reinstall')

    def test_monotonic_directory_before_role_transfers(self):
        self.installed()
        revision = '1' + '0' * 5000
        key, entry = '1' * 64, ['9' * 5000, 'a' * 64]
        self.io.facts['directory'] = {key: entry}
        self.operator.apply('checkpoint')
        self.io.facts['directory'] = {key: [revision, 'b' * 64]}
        self.operator.apply('verify')
        self.operator.apply('checkpoint')
        self.io.calls.clear()
        floor = self.operator.progress.read_bytes()
        for routes in ({}, {key: entry}, {key: [revision, 'a' * 64]}, {'2' * 64: ['12', 'b' * 64]}):
            with patch.dict(self.io.facts, directory=routes):
                self.assert_progress_regression('executor directory', floor)
        for bad in (10, True, '010', '11.', '0', '-2'):
            self.io.facts['directory'] = {key: [bad, 'a' * 64]}
            self.refuse('checkpoint', 'invalid directory')

    def test_missing_floor_and_rollback_to_empty_is_not_initial_provisioning(self):
        self.installed()
        self.operator.apply('activate')
        self.io.facts['managed'] = ['d' * 64]
        self.operator.apply('checkpoint')
        floor = self.operator.progress.read_bytes()
        self.io.alive.clear()
        self.io.calls.clear()
        self.io.facts['managed'] = []
        self.refuse('checkpoint', 'progress regressed: managed')
        self.operator.progress.unlink()
        for action in ('checkpoint', 'activate', 'reinstall', 'restore-controllers', 'restore-services'):
            with self.assertRaisesRegex(SystemExit, 'missing progress witness'):
                op.Operator(self.io, self.state).apply(action)
        self.assertFalse(self.operator.progress.exists())
        self.assert_inspections_only()
        # Even the original intents and receipt cannot regenerate the floor.
        self.operator.completed.unlink()
        self.refuse('finalize', 'missing progress witness')
        self.assertFalse(self.operator.progress.exists() or self.operator.completed.exists())
        self.operator.progress.write_bytes(floor)
        self.operator.progress.chmod(0o600)
        self.refuse('finalize', 'expected an initial progress reservation')
        self.assertEqual(self.operator.progress.read_bytes(), floor)

    def test_reservation_before_roster_intent(self):
        self.operator.apply('prepare')
        write = op.publish

        def lose_power(path, *args, **kwargs):
            if path == self.operator.started:
                raise TimeoutError('before roster intent')
            return write(path, *args, **kwargs)

        with patch.object(op, 'publish', side_effect=lose_power), self.assertRaises(TimeoutError):
            self.operator.apply('finalize')
        self.assertNotIn(('c1', 'roster'), self.io.calls)
        seed = self.operator.progress.read_text()
        self.io.calls.clear()
        self.operator.progress.write_text('{"initial": "foreign"}')
        self.refuse('finalize', 'expected an initial progress reservation')
        self.operator.progress.write_text('{"initial": "foreign",' + seed[1:])
        self.assertRaisesRegex(ValueError, 'ambiguous JSON key', self.operator.apply, 'finalize')
        self.assert_inspections_only()
        self.operator.progress.write_text(seed)
        self.assertRaisesRegex(TimeoutError, 'lost SSH reply', self.operator.apply, 'finalize')
        self.operator.apply('finalize')
        self.assertEqual(self.operator.progress.read_text(), seed)
        self.refuse('verify', 'missing progress witness')
        self.operator.apply('checkpoint')
        self.operator.apply('verify')
        self.assertNotEqual(self.operator.progress.read_text(), seed)
        self.assertEqual(self.io.calls.count(('c1', 'roster')), 1)

    def test_witness_cannot_be_reset_on_a_live_installation(self):
        self.installed()
        witness = json.loads(op.read(self.operator.progress))
        self.io.facts['managed'] = ['d' * 64]
        self.operator.progress.write_text(json.dumps(witness | {'binding': 'old'}))
        self.refuse('checkpoint', 'foreign progress witness')
        self.operator.progress.unlink()
        self.refuse('checkpoint', 'missing progress witness')
        self.io.facts.pop('journal_b')
        self.refuse('checkpoint', 'incomplete progress')

    def test_no_state_is_not_fresh(self):
        self.io.fresh = False
        self.refuse('prepare', 'already provisioned')
        self.assertFalse(self.io.calls)
        self.assertFalse(self.operator.pending.exists())

    def test_only_role_specific_inputs(self):
        _, roles = self.operator.inputs(self.io.inventory['hosts'])
        self.assertEqual(roles['ea'], {'ca.pem': 'cert', 'password': 'alpha'})
        self.assertEqual(roles['w1'], {'ca.pem': 'cert', 'password': 'worker', 'trusted': 'one two', 'signing': 'out'})
        self.assertEqual(roles['c2'], {'ca.pem': 'cert', 'password': 'controller', 'input-key': 'two'})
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
        self.assertFalse(self.operator.pending.exists())

    def test_directory_lock_excludes_simultaneous_operator_and_releases_after_failure(self):
        with self.assertRaises(TimeoutError), op.locked(self.state):
            with self.assertRaises(BlockingIOError), op.locked(self.state):
                self.fail('concurrent state writer')
            raise TimeoutError('lost reply')
        with op.locked(self.state):
            self.assertFalse(self.operator.pending.exists())

    def test_checkpoint_permissions_and_no_overwrite(self):
        path = self.operator.pending
        op.publish(path, self.record)
        with self.assertRaises(FileExistsError):
            op.publish(path, 'new')
        self.assertEqual(json.loads(op.read(path)), self.record)
        path.chmod(0o644)
        with self.assertRaises(SystemExit):
            op.read(path)
        path.unlink()
        path.symlink_to(self.operator.state / 'public.json')
        with self.assertRaises(SystemExit):
            op.read(path)

    def test_fresh_only_bootstrap(self):
        self.operator.apply('prepare')
        self.refuse('bootstrap', 'do not provision')

    def transport(self):
        for name, value in [('identity', 'fixture'), ('known_hosts', 'c1 ssh-ed25519 one')]:
            file = self.state / name
            file.write_text(value)
            file.chmod(0o600)
        (self.inputs / 'ca.pem').write_text('-----BEGIN CERTIFICATE-----')
        return op.Transport({'writer': 'infra', 'hosts': {'c1': {}}}, self.state, True)

    def test_database_preflight(self):
        tx = self.transport()
        (self.state / 'admin-password').write_text('fixture-admin')
        (self.state / 'admin-password').chmod(0o600)
        self.enterContext(patch.dict(os.environ, HYDRA_STATIC_BOOTSTRAP='test.sql', PGHOSTADDR='other'))
        run = self.enterContext(patch.object(op.subprocess, 'run'))
        check = self.enterContext(patch.object(tx, 'observe'))
        run.return_value.returncode = 0
        run.return_value.stdout = 'occupied\n'
        with self.assertRaisesRegex(SystemExit, 'already present'):
            tx.bootstrap()
        self.assertEqual(run.call_count, 1)
        check.assert_not_called()
        run.reset_mock()
        run.return_value.stdout = 't\ninitialized\n'
        tx.bootstrap()
        check.assert_called_once_with('fresh')
        self.assertEqual(run.call_count, 5)
        logins = [('admin', 'postgres', 'fixture-admin'), ('control', 'source_a', 'controller'),
                  ('worker', 'managed', 'worker'), ('eval_a', 'journal_a', 'alpha'), ('eval_b', 'journal_b', 'beta')]
        for call, (role, db, secret) in zip(run.call_args_list, logins, strict=True):
            env = call.kwargs['env']
            self.assertEqual(call.args[0][:8], ['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-U', 'hydra_' + role, '-d', db])
            self.assertEqual(call.kwargs['timeout'], 180 if role == 'admin' else 20)
            self.assertEqual(env['PGSSLMODE'], 'verify-full')
            self.assertEqual(env['PGHOST'], 'infra')
            self.assertNotIn('PGHOSTADDR', env)
            self.assertNotIn('fixture-admin', str(call.args))
            self.assertEqual(env['PGPASSWORD'], secret)
            self.assertEqual(role == 'admin', 'HYDRA_CONTROL_PASSWORD' in env)

    def test_observations_cannot_override_writer(self):
        tx = self.transport()
        untrusted = self.state / 'observer.conf'
        untrusted.write_text('[managed]\nhostaddr=other\n')
        self.enterContext(patch.dict(os.environ, PGSERVICEFILE=str(untrusted), PGHOSTADDR='other',
                                     PGSSLMODE='disable', PGPASSWORD='unexpected'))
        files = []

        def observe(cmd, *, env, **kwargs):
            self.assertEqual(env['PGHOST'], 'infra')
            self.assertEqual(env['PGSSLMODE'], 'verify-full')
            self.assertEqual(env['PGSSLROOTCERT'], str(self.inputs / 'ca.pem'))
            self.assertNotIn('PGHOSTADDR', env)
            self.assertNotIn('PGPASSWORD', env)
            path = Path(env['PGSERVICEFILE'])
            op.private(path)
            files.append((path, path.read_text()))
            return '{}'

        shell = self.enterContext(patch.object(op.subprocess, 'check_output', side_effect=observe))
        for phase in ('live', 'roster', 'balances', 'delivery', 'progress'):
            with self.assertRaisesRegex(SystemExit, 'requires the independent observer'):
                tx.observe(phase)
        shell.assert_not_called()
        tx.observe('owner-live')
        self.assertEqual(shell.call_args.args[0], ['observe-static-fleet', 'live'])
        expected = dict.fromkeys(('managed', 'source_a', 'source_b', 'ledger_a', 'ledger_b'), ('control', 'controller'))
        expected.update(journal_a=('eval_a', 'alpha'), journal_b=('eval_b', 'beta'))
        self.assertEqual(files[0][1], ''.join(f'[{db}]\ndbname={db}\nuser=hydra_{role}\npassword={secret}\n'
                                              for db, (role, secret) in expected.items()))
        self.assertFalse(files[0][0].exists())
        (self.state / 'grants-started.json').touch()
        with self.assertRaisesRegex(SystemExit, 'owner observations disabled'):
            tx.observe('owner-live')
        (self.inputs / 'password-eval-a').unlink()
        pw = self.inputs / 'observer-password'
        pw.write_text('independent')
        pw.chmod(0o600)
        ledgers = ('managed', 'ledger_a', 'ledger_b')
        for phase, databases, row, sql in [
            ('balances', ledgers, dict(unfinished=1, held=2, unpaired=0),
             'SELECT evidence FROM hydra_fleet_observer.balances WHERE NOT pg_is_in_recovery()'),
            ('delivery', (*ledgers, 'journal_a', 'journal_b', 'source_a', 'source_b'), dict(format=7, invalid=0, tokens=[]),
             "SELECT evidence->'delivery' FROM hydra_fleet_observer.snapshot"),
        ]:
            with patch.object(op.subprocess, 'check_output', return_value=json.dumps(row)) as calls:
                self.assertEqual(tx.observe(phase), dict.fromkeys(databases, row))
            for call, db in zip(calls.call_args_list, databases, strict=True):
                self.assertEqual(call.args[0], [*op.PSQL, '-U', 'hydra_observer', '-d', db, '-c', sql])
                self.assertEqual(call.kwargs, dict(text=True, timeout=30, env=tx.database_env() | dict(
                    PGPASSWORD='independent', PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=10000')))
        pw.write_text('independent\nhost=other')
        with self.assertRaisesRegex(SystemExit, 'password format'):
            tx.observe()
        shell.assert_called_once()

    def test_observer_projects_the_original_owner_shapes(self):
        tx = self.transport()
        op.publish(self.inputs / 'observer-password', 'independent')
        scopes = dict(a='1122', b='3344')
        rows = {db: dict(db=db, kind=db.split('_')[0], oid=i, sysId='123', field=db)
                for i, db in enumerate(op.DATABASES, 1)}
        for lane in 'ab':
            rows['ledger_' + lane]['scope'] = scopes[lane]
        rows['managed']['scope'] = '5566'
        directory = {'a' * 64: ['9' * 5000, 'b' * 64]}
        facts = {db: [op.fingerprint(db)] for db in op.DATABASES}
        progress = {db: dict(facts=v, directory=directory if db == 'managed' else {}) for db, v in facts.items()}

        order = []

        def query(cmd, **kwargs):
            db, _, sql = cmd[-3:]
            self.assertEqual(cmd[-5:-3], ['hydra_observer', '-d'])
            if sql == 'SELECT evidence FROM hydra_fleet_observer.progress WHERE NOT pg_is_in_recovery()':
                order.append(db)
                return json.dumps(progress[db])
            self.assertEqual(sql, 'SELECT evidence FROM hydra_fleet_observer.installation WHERE NOT pg_is_in_recovery()')
            return json.dumps(rows[db])

        with patch.object(op.subprocess, 'check_output', side_effect=query):
            self.assertEqual(tx.observe(), dict(managed=dict(field='managed', scope='5566'), lanes={
                lane: {kind: dict(field=f'{kind}_{lane}') for kind in ('source', 'journal', 'ledger')} for lane in 'ab'}))
            self.assertEqual(tx.observe('roster'), [dict(lane=k, scope=v) for k, v in scopes.items()])
            self.assertEqual(tx.observe('progress'), facts | dict(directory=directory))
            self.assertEqual(order, ['managed', 'journal_a', 'journal_b', 'ledger_a', 'ledger_b', 'source_a', 'source_b'])
            progress['source_b']['directory'] = directory
            with self.assertRaisesRegex(SystemExit, 'invalid progress'):
                tx.observe('progress')
            for bad in (dict(db='journal_a'), dict(kind='managed'), dict(sysId='456'), dict(oid=1), dict(oid=True)):
                with patch.dict(rows['journal_b'], bad), self.assertRaises(SystemExit):
                    tx.observe()
        # All owner passwords are still present. Even on a failed query
        # with apparently valid output, no second connection is allowed.
        failure = op.subprocess.CalledProcessError(1, 'psql', output=json.dumps(rows['managed']))
        with patch.object(op.subprocess, 'check_output', side_effect=failure) as calls:
            with self.assertRaises(op.subprocess.CalledProcessError):
                tx.observe()
            calls.assert_called_once()
        for raw in ('', '{}\n{}', '{"x":0,"x":1}'):
            with patch.object(op.subprocess, 'check_output', return_value=raw) as calls, self.assertRaises(ValueError):
                tx.observe('progress')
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
            with self.assertRaisesRegex(SystemExit, 'host pins'):
                op.Transport(config, self.state, False)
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
        self.assertIn('ConnectTimeout=15', args)
        self.assertNotIn('ServerAliveInterval=30', args)
        self.assertIn('ControlPath=none', args)
        self.assertIn('StrictHostKeyChecking=yes', args)
        self.assertIn('ssm start-session --target %h', ' '.join(args))
        self.assertNotIn('only-stdin', str(args))
        self.assertIn('only-stdin', run.call_args.kwargs['input'])


if __name__ == '__main__':
    unittest.main()
