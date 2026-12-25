"""Counterexamples to status-only, count-only, or self-consistency checks."""
from contextlib import redirect_stdout
import copy
from hashlib import sha256
from io import StringIO
import json
import unittest

from settlement import ObservedGrant, exact_builds, exact_evaluations, publication_retried, unique_processes


class EvaluationTests(unittest.TestCase):
    expected = {1: ('a', 'first'), 1001: ('b', 'second')}
    selected = {1: 'first.drv', 1001: 'second.drv'}

    def evidence(self, a, b):
        # Supply physical slots explicitly, e.g. b='ba' is a legacy B rescue.
        # Build all the evidence, including the predecessor, ticket and child
        # pins, so a wrong-slot example is otherwise a consistent delivery.
        lanes = {k: dict(attempts=[], runs=[], ledger=[], successors=[]) for k in 'ab'}
        children = []
        for rid, (lane, trigger) in self.expected.items():
            data = lanes[lane]
            slots = {'a': a, 'b': b}[lane]
            final = len(slots) - 1
            fields = [lane.encode(), b'submission', b'resolution']
            data['runs'].append([rid, trigger, *[sha256(field).hexdigest() for field in fields]])
            enrollment = dict(invocation=str(rid), number='0', scope=fields[0].hex(),
                              request=fields[1].hex(), binding=fields[2].hex())
            policy = lane * 64
            descriptors = []
            names = ['a_prefix', 'job'] if final else ['job']
            raw = [json.dumps(dict(attrPath=['ci', name], drvPath=self.selected[rid], outputs={'out': None}))
                   for name in names]
            for number, slot in enumerate(slots):
                authority = 'hydra-journal-v1:' + slot * 64
                token = bytes([number]) * 32
                binding = (b'\0hydra.jobset-operation.v1' + token + lane.encode()).hex()
                work = dict(invocation=str(rid), attempt=str(number), requiresAuthority=True,
                            authority=authority, operation=list(token), profileBinding=lane)
                descriptors.append(json.dumps(dict(work=json.dumps(work))))
                grant = dict(policy=policy, claimant='4', descriptor=descriptors[-1], enrollment=enrollment)
                seal = b'"completed"'.hex() if number == final else None
                pages = [[n, text.encode().hex()] for n, text in enumerate(raw[:number + 1])]
                lanes[slot]['attempts'].append([rid, number, False, len(pages), seal, pages, binding, authority])
                reports = [] if number else [[0, ['ci', names[0]], pages[0][1]]]
                data['ledger'].append([rid, 0, 'succeeded', 3 + final, 3 + number, number, False,
                                       None if number else 1, None, None, False, grant, reports])
            head = dict(invocation=str(rid), attempt=str(final), authority=authority, binding=binding,
                        operation=str(3 + final), assignment=str(final), ordinal=str(final), name=['ci', 'job'],
                        output='out', derivation=self.selected[rid], outputs=[['out', None]])
            citation = dict(managedEvaluation=[policy, [str(rid), '0']], headlessReport=head,
                            firstEvaluation=['4', [descriptors[-1], raw[-1]]])
            if final:
                citation['predecessorEvaluation'] = ['3', ['4', descriptors[0]]]
            encoded = json.dumps(citation)
            pin = sha256(encoded.encode()).hexdigest()
            children.append([rid + 2000, rid, 0, final, ['ci', 'job'], 'out', pin, encoded])
            if final:
                launch = [lane, [trigger.encode().hex(), [fields[1].hex(), fields[2].hex()]]]
                kept = dict(start=0, rows=[[0, raw[0]]], marker=None)
                suffix = dict(start=1, rows=[[1, raw[1]]], marker=[2, seal])
                transfer = ['report-successor-v1', [policy, [launch, [descriptors, kept['rows']]]]]
                proof = dict(trigger=launch, policy=policy, installed=policy, descriptors=descriptors,
                             authorized=descriptors, transfer=transfer)
                data['successors'].append([rid, 0, 3, 4, 'proof', rid + 2000, 'successor-selection-v1',
                                           [str(rid), '0'], '3', '4', kept, kept, suffix, pin, proof])
        return dict(lanes=lanes, children=children)

    def test_physical_journals_do_not_follow_source_ledger_in_shared_mode(self):
        for a, b, rescued, shared in [('a', 'b', None, False), ('a', 'a', None, True),
                                      ('a', 'ba', 1001, False), ('a', 'ab', 1001, True),
                                      ('ab', 'ba', (1, 1001), False), ('ab', 'ab', (1001, 1), True)]:
            with self.subTest(a=a, b=b):
                snapshot = self.evidence(a, b)
                result = exact_evaluations(snapshot, self.expected, rescued, shared=shared)
                self.assertEqual(result, (self.selected, []))
                with self.assertRaisesRegex(AssertionError, 'wrong physical journal'):
                    exact_evaluations(snapshot, self.expected, rescued, shared=not shared)
        for b in ('aa', 'bb', 'ba'):
            with self.subTest(b=b), self.assertRaisesRegex(AssertionError, 'wrong physical journal'):
                exact_evaluations(self.evidence('ab', b), self.expected, (1, 1001), shared=True)

    def test_two_rescues_retain_exact_charges_and_child_pins(self):
        snapshot = self.evidence('ab', 'ab')
        for label in [None, 1, (1, 1, 1001), (1, 1001, 2001)]:
            with self.subTest(label=label), self.assertRaises(AssertionError):
                exact_evaluations(snapshot, self.expected, label, shared=True)

        def check():
            return exact_evaluations(snapshot, self.expected, (1, 1001), shared=True)

        child = snapshot['children'][1]
        pin, child[6] = child[6], snapshot['children'][0][6]
        with self.assertRaises(AssertionError):
            check()
        child[6] = pin
        for lane in 'ab':
            first, second = snapshot['lanes'][lane]['ledger']
            first[2], first[6] = 'pending', True
            with self.assertRaises(AssertionError):
                check()
            second[2], second[6] = 'pending', True
        with redirect_stdout(StringIO()) as log:
            self.assertEqual(check(), (self.selected, [(1, 0, 3), (1, 1, 4), (1001, 0, 3), (1001, 1, 4)]))
        self.assertIn('H8:', log.getvalue())


class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.expected = {(1, 0): ObservedGrant(9, 82, 20, 'old', 'terminated'), (1, 1): ObservedGrant(9, 81, 19, 'live')}
        self.rows = [
            [9, 0, 'succeeded', 81, op, n, False, claimant, 'retired-claimed', actor.encode().hex(),
             (quiet or 'whole-action-joined').encode().hex(), 'abc', 'hydra-realization:1:{"derivationPath":"demo"}']
            for (_, n), (_, op, claimant, actor, quiet) in self.expected.items()]

    def check(self, rows):
        exact_builds({'builds': rows, 'children': [[9, 1]]}, {1: 'demo'}, reassigned=1, physical=self.expected)

    def test_independent_winner(self):
        self.check(self.rows)
        for index, value in [(4, 83), (7, 20), (9, b'old'.hex()), (6, True), (10, None)]:
            rows = copy.deepcopy(self.rows)
            rows[1][index] = value
            if index == 4:
                # Coordinated edit: winning op agrees with the final row, but
                # not with the separately observed replan and live worker.
                for row in rows:
                    row[3] = value
            with self.subTest(field=index), self.assertRaises(AssertionError):
                self.check(rows)
        self.rows[0][10] = b'wrong retirement'.hex()
        with self.assertRaises(AssertionError):
            self.check(self.rows)

    def test_join_not_just_quiet(self):
        self.check(self.rows)
        for value in (b'prevented-before-launch', b'pod-terminated:old', b'ABCD'):
            rows = copy.deepcopy(self.rows)
            rows[1][10] = value.hex()
            with self.subTest(value=value), self.assertRaises(AssertionError):
                self.check(rows)
        # Even a self-consistent witness cannot turn death into a join.
        self.expected[1, 1] = self.expected[1, 1]._replace(retirement='pod-terminated:live')
        self.rows[1][10] = b'pod-terminated:live'.hex()
        with self.assertRaises(AssertionError):
            self.check(self.rows)

    def test_joined_predecessor_cannot_be_confused_with_termination(self):
        snapshot = {'builds': self.rows, 'children': [[9, 1]]}
        def check(**labels):
            exact_builds(snapshot, {1: 'demo'}, physical=self.expected, **labels)

        with self.assertRaises(AssertionError):
            check(joined=1)
        self.expected[1, 0] = self.expected[1, 0]._replace(retirement='whole-action-joined')
        self.rows[0][10] = b'whole-action-joined'.hex()
        check(joined=1)
        for other in ({'reassigned': 1}, {'unused': 1}, {'joined': 2}, {'joined': 1, 'reassigned': 1}):
            with self.subTest(other=other), self.assertRaises(AssertionError):
                check(**other)

    def test_replacement_requires_independent_evidence(self):
        with self.assertRaises(AssertionError):
            exact_builds({'builds': self.rows, 'children': [[9, 1]]}, {1: 'demo'}, reassigned=1)
        for field, index, value in [('actor', 9, 'old'), ('claimant', 7, 20)]:
            rows = copy.deepcopy(self.rows)
            rows[1][index] = value.encode().hex() if field == 'actor' else value
            physical = self.expected | {(1, 1): self.expected[1, 1]._replace(**{field: value})}
            with self.subTest(field=field), self.assertRaises(AssertionError):
                exact_builds({'builds': rows, 'children': [[9, 1]]}, {1: 'demo'}, reassigned=1, physical=physical)

    def test_reused_worker_cannot_hide_swapped_request_ids(self):
        first = self.rows[1].copy()
        first[5] = 0
        second = first.copy()
        second[0] = 10
        snapshot = {'builds': [first, second], 'children': [[9, 1], [10, 2]]}
        observed = {(1, 0): ObservedGrant(9, 81, 19, 'live'), (2, 0): ObservedGrant(10, 81, 19, 'live')}
        exact_builds(snapshot, {1: 'demo', 2: 'demo'}, physical=observed)
        with self.assertRaises(AssertionError):
            exact_builds(snapshot, {1: 'demo', 2: 'demo'}, physical={
                (1, 0): observed[2, 0], (2, 0): observed[1, 0]})
        sample = {'first': ('10', 'seen'), 'second': ('20', 'backlog'), 'third': None}
        self.assertEqual(unique_processes(sample), sample)
        with self.assertRaises(AssertionError):
            unique_processes(sample | {'third': ('30', 'seen')})

    def test_refused_versus_assigned(self):
        refused = self.rows[0].copy()
        refused[4:11] = [83, None, False, 21, None, None, None]
        self.check(self.rows + [refused])
        for index, value in [(5, 2), (6, True), (8, 'claimed'), (9, 'actor'), (10, 'quiet')]:
            changed = refused.copy()
            changed[index] = value
            with self.subTest(field=index), self.assertRaises(AssertionError):
                self.check(self.rows + [changed])

    def test_late_worker_did_not_claim(self):
        physical = self.expected | {(1, 0): ObservedGrant(9, 82, 20, None)}
        self.rows[0][8:11] = ['retired-unused', None, None]

        def check(rows, **kwargs):
            exact_builds({'builds': rows, 'children': [[9, 1]]}, {1: 'demo'}, **kwargs)

        check(self.rows, unused=1, physical=physical)
        for args in [{'reassigned': 1}, {'unused': 1}, {'unused': 1, 'physical': self.expected},
                     {'unused': 1, 'physical': physical, 'reassigned': 1}, {'unused': 2, 'physical': physical}]:
            with self.subTest(args=args), self.assertRaises(AssertionError):
                check(self.rows, **args)
        for i, v in [(4, 83), (5, None), (6, True), (7, 19), (8, 'retired-claimed'), (9, 'dead'), (10, 'quiet')]:
            changed = copy.deepcopy(self.rows)
            changed[0][i] = v
            with self.subTest(field=i), self.assertRaises(AssertionError):
                check(changed, unused=1, physical=physical)

    def test_publication_retry(self):
        lost = 'discarded 200 worker PUT /bucket/x\n'
        blocked = 'withheld retry worker HEAD /bucket/x\n'
        success = 'forwarded 200 worker GET /bucket/x\n'

        def check(trace):
            return publication_retried(trace, 'worker', '/bucket/x')

        self.assertTrue(check(lost + blocked + success))
        for trace in [success + lost + blocked, lost + blocked, lost + success, blocked + success,
                      lost + blocked + success.replace('worker', 'receiver'),
                      lost + blocked + success.replace('/x', '/y'),
                      lost + blocked + success.replace('200', '403')]:
            self.assertFalse(check(trace), trace)
