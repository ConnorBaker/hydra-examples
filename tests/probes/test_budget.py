"""Negative controls for evidence not implied by a correct final child count."""
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from contextlib import redirect_stdout
from io import StringIO

from budget import BudgetTrial, CLEAR, POLICY, expected_visits, pending_attempts


class Evidence(unittest.TestCase):
    full = {'a': {1}, 'b': set()}
    jobs = [SimpleNamespace(run_id=1, trigger_id='a1', lane='a'),
            SimpleNamespace(run_id=1001, trigger_id='b1', lane='b')]

    def test_partial_window(self):
        roster = [1001, 1002, 1003]
        self.assertEqual(expected_visits(1001, 1002, roster)[:13], [1002] + roster * 4)
        self.assertEqual(expected_visits(1002, 1002, roster)[:12], roster * 4)
        with self.assertRaises(AssertionError):
            expected_visits(1001, 1003, roster)

    def test_uncovered_begin_or_assignment(self):
        prefix = b'{"attrPath":["ci","prefix"]}'.hex()
        primary = dict(runs=[[1, 'a1']], attempts=[[1, 0, False, 1, None, [(0, prefix)]]], ledger=[[1]], successors=[])
        peer = dict(runs=[[1001, 'b1']], attempts=[], ledger=[], successors=[])
        evidence = dict(lanes=dict(a=primary, b=peer), children=[], builds=[])
        self.assertEqual(pending_attempts(evidence, self.jobs, self.full), {1})
        for lane, table, row in [('a', 'attempts', [1001, 0, False, 0, None, []]),
                                 ('b', 'attempts', [1001, 0, False, 0, None, []]), ('b', 'ledger', [1001])]:
            broken = deepcopy(evidence)
            broken['lanes'][lane][table].append(row)
            with self.assertRaises(AssertionError):
                pending_attempts(broken, self.jobs, self.full)

    def test_wrong_charge_or_binding(self):
        def cpu(units):
            return [dict(name='cpu', units=units)]

        local = [1, 0, 3, 0, 4, [1], cpu(1)]
        trial = SimpleNamespace(read_rows=lambda *_: json.dumps(local))
        self.assertEqual(BudgetTrial.local(trial, 'a'), {1})
        local[5] = [2]
        with self.assertRaises(AssertionError):
            BudgetTrial.local(trial, 'a')
        grant = dict(id=dict(ledgerHistory='a', generation='0', operation='3', request='1'),
                     held=True, claimant='4', assignment=0, swappingFrom=None, demand=cpu(1))
        lanes = [dict(jobset=k, ledgerHistory=k, heldCount=len(ids), usedUnits=cpu(len(ids)),
                      queuedRegistrations=0) for k, ids in self.full.items()]
        snapshot = dict(POLICY, enrolledLanes=lanes, usedUnits=cpu(1), availableUnits=cpu(7), heldGrants=[grant])
        trial = SimpleNamespace(local=self.full.get, pooled=True, histories=dict(a='a', b='b'),
                                reconcile=lambda *_: json.dumps(snapshot))
        # Row order on the wire is not part of the backlog observation.
        with redirect_stdout(StringIO()) as report:
            BudgetTrial.check(trial, self.full, CLEAR)
            lanes.reverse()
            BudgetTrial.check(trial, self.full, dict(reversed(CLEAR.items())))
        normal, reversed_rows = report.getvalue().splitlines()
        self.assertEqual(normal, reversed_rows)
        for error in [dict(claimant='9'), dict(assignment=1), dict(swappingFrom='5'), dict(demand=cpu(2))]:
            snapshot['heldGrants'] = [grant | error]
            with self.assertRaises(AssertionError):
                BudgetTrial.check(trial, self.full, CLEAR)

    def test_missing_enrollment(self):
        receipt = dict(managedWarmQueue=dict(rule=dict(placements=[dict(operation=n) for n in ('80', '81')])))
        rows = ['[10,0,80,9,"hash1"]', '[10,0,81,9,"hash2"]']
        trial = SimpleNamespace(receipts=dict(a=receipt), read_rows=Mock(return_value='\n'.join(rows)))
        final = dict(children=[[10, 1]])
        self.assertEqual(len(BudgetTrial.placements(trial, final, self.jobs)), 2)
        trial.read_rows.return_value = rows[0]
        with self.assertRaises(AssertionError):
            BudgetTrial.placements(trial, final, self.jobs)
