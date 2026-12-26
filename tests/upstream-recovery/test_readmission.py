"""Offline counterexamples for the H16 observers, not database acceptance."""
import unittest
from copy import deepcopy

from fenced import verify_charges
from replan import Snapshot, verify

KEY = 2**63
OLD, NEW = 'worker-20-boot-1', 'worker-20-boot-2'


def snapshot(step):
    transferred = step >= 4
    actor = NEW if step >= 3 else OLD
    opening = (2, 3, 3, 4, 4, 4)[step]
    active = opening != 3
    gate = (opening, active, actor, actor if active else None, f'token-{opening}')
    target = ({'activated': True}, {'claimant': 19}, {'revision': 1}, 'worker-19-boot-1')
    tables = {'recoverable_requests': [{'request_id': KEY, 'generation': 0, 'state': 'pending',
                                       'winning_operation': 82 if transferred else 81}],
              'recoverable_grants': [{'request_id': KEY, 'descriptor': 'original'}],
              'slot_grants': [{'request_id': KEY + 11, 'charges': [1]}],
              'launches': [{'request_id': KEY + 10, 'assignment': 0}]}
    grants = [(KEY, 0, 81, 0, 19, not transferred, [1])]
    launches = []
    if transferred:
        grants.append((KEY, 0, 82, 1, 20, True, [1]))
        launches.append((KEY, 0, 0, 'retired-unused', None))
    if step == 5:
        launches.append((KEY, 0, 1, 'claimed', NEW))
    grants.extend([(KEY + 10, 0, 101, 0, 19, True, [1]), (KEY + 11, 0, 201, 0, 19, True, [1])])
    launches.append((KEY + 10, 0, 0, 'claimed', 'worker-19-boot-1'))
    return Snapshot(gate, tables, grants, launches, target)


class Readmission(unittest.TestCase):
    def test_exact_charge_and_winner(self):
        grants = [(KEY, 0, 101, 19, 0, True, [1])]
        requests = [(KEY, 0, 'pending', 101)]
        verify_charges([], [(KEY, 0, 'pending', None)], False, False)
        verify_charges(grants, requests, True, False)
        with self.assertRaises(AssertionError):
            verify_charges(grants, [(KEY, 0, 'pending', 201)], True, False)
        grants[0][-1][0] = 0
        with self.assertRaises(AssertionError):
            verify_charges(grants, requests, True, False)

    def test_replacement_boundaries(self):
        states = [snapshot(i) for i in range(6)]
        verify(states)
        for name, mutate in {
            'disabled original': lambda s: s[2].target[0].update(activated=False),
            'changed original route': lambda s: s[3].target[2].update(revision=2),
            'early winner': lambda s: s[1].tables['recoverable_requests'][0].update(winning_operation=82),
            'altered peer': lambda s: s[2].tables['slot_grants'][0].update(charges=[2]),
            'lost hold': lambda s: s[2].grants.pop(0),
            'changed descriptor': lambda s: s[2].tables['recoverable_grants'][0].update(descriptor='other'),
            'wrong assignment': lambda s: s[4].grants.__setitem__(1, (KEY, 0, 82, 0, 20, True, [1])),
            'old winner': lambda s: s[4].tables['recoverable_requests'][0].update(winning_operation=81),
            'old actor': lambda s: s[5].launches.__setitem__(1, (KEY, 0, 1, 'claimed', OLD)),
            'changed peer': lambda s: s[5].tables['launches'][0].update(assignment=1),
            'lost peer': lambda s: s[5].grants.pop(),
            'early claim': lambda s: s[4].launches.append((KEY, 0, 1, 'claimed', NEW)),
        }.items():
            changed = deepcopy(states)
            mutate(changed)
            with self.subTest(name=name), self.assertRaises(AssertionError):
                verify(changed)
        states[3] = states[3]._replace(fallback=(4, True, NEW, NEW, 'token-2'))
        with self.assertRaises(AssertionError):
            verify(states)
