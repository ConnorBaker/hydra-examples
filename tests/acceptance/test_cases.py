"""Synthetic log controls; no Git, Nix, database, or archived artifacts required."""

import json
import unittest

from cases import PROBES, check_probe

EMPTY = "H15: backlog expected {'a': 0, 'b': 0} from A/B {'a': 0, 'b': None} {'a': None, 'b': 0}"
WAIT_B = "H15: backlog expected {'a': 0, 'b': 1} from A/B {'a': 0, 'b': None} {'a': None, 'b': 1}"
COLD = ['H15: not-submitted: missing scheduled trigger; unchanged evidence and seven dumps',
        'H15: budget-b-1: missing grouped realization; unchanged evidence and seven dumps']

DRAIN = ('server started\nhydra-listener-drain> Listener drain: pending Start and blocked producer both unsafe; '
         'stable idle receipt, stale target refused, replacement delivered the original child, '
         'one released grant, exact replay.\nserver stopped\n')
SHARED = ('Shared evaluation: both profiles on one primary, two authorized recoveries on one peer, '
          'four delivered children, exact replay and no remaining evaluator holds. No builds run.')
SATURATION = ('Shared saturation: A held four and queued its fifth while B was idle; B started on the same '
              'primary. All six delivered and replayed with zero evaluator holds.')


class Packaged(unittest.TestCase):
    def test_matrix(self):
        self.assertEqual(list(PROBES)[:2], ['gateway', 'drain'])
        self.assertEqual(PROBES['gateway'], {'sharedEvaluation': True, 'gatewayLookup': True})
        self.assertEqual(PROBES['drain'], {'sharedEvaluation': True, 'listenerDrain': True})
        self.assertEqual(len(PROBES), 42)
        self.assertEqual(len({json.dumps(p, sort_keys=True) for p in PROBES.values()}), 42)
        for mode in ('hosts', 'pods'):
            for lane in 'ab':
                for suffix in ('trial', 'backlog', 'receiver', 'receiver-unpooled', 'roster-2', 'roster-2-unpooled',
                               'roster-3', 'roster-3-unpooled', 'roster-4', 'roster-4-unpooled'):
                    case = suffix.split('-')[0]
                    probe = {'case': case, 'lane': lane, 'strict': True, 'pooled': 'unpooled' not in suffix}
                    if case == 'roster':
                        probe['size'] = int(suffix.split('-')[1])
                    self.assertEqual(PROBES[f'{mode}-{lane}-{suffix}'],
                                     {'sharedEvaluation': True, 'budgetTrial': mode, 'budgetProbe': probe})

    def test_routing(self):
        log = DRAIN
        check_probe('drain', log)
        for name, text in [('drain', log + 'BLOCKER'), ('drain', log + log), ('drain', log[:80]),
                           ('shared-evaluation', log), ('gateway', log), ('unknown', log)]:
            with self.assertRaises(ValueError):
                check_probe(name, text)

    def test_gateway_requires_live_and_outage_observations(self):
        first = ('H13: six exact ledger fallbacks during primary outage, six live reads after restart; '
                 'lookup, journal, grants, child bindings and cursors unchanged.')
        second = ('H13: unread reply and gateway loss, exact peer lookup, intervening work and restart; '
                  'both gateways read and replayed three handles with unchanged evidence. Force conflicts, '
                  'malformed and foreign lookups refused. Three deliveries, no evaluator holds or builds run.')
        log = first + '\n' + second
        check_probe('gateway', log)
        for bad in (first, second, second + '\n' + first, log.replace('six live', 'five live')):
            with self.assertRaises(ValueError):
                check_probe('gateway', bad)

    def test_shared_evaluation_requires_both_observations(self):
        first, second = SHARED, SATURATION
        check_probe('shared-evaluation', first + '\n' + second)
        for bad in (first, second, second + '\n' + first, first + '\n' + first):
            with self.assertRaises(ValueError):
                check_probe('shared-evaluation', bad)

    def test_receiver(self):
        log = '\n'.join(['H15: strict receiver lane=b size=None pooled=False hosts=False', *COLD,
                         'H15: strict receiver completed; blockers=0'])
        check_probe('pods-b-receiver-unpooled', log)
        for name in ('pods-b-receiver', 'pods-a-receiver-unpooled', 'hosts-b-receiver-unpooled'):
            with self.assertRaises(ValueError):
                check_probe(name, log)
        with self.assertRaises(ValueError):
            check_probe('pods-b-receiver-unpooled', log.replace(COLD[1], COLD[0]))

    def test_backlog(self):
        log = (f'H15: strict backlog lane=b size=None pooled=True hosts=False\n{EMPTY}\n'
               f'H15: b Starts [] free 8 waiting [1001]\n{WAIT_B}\nH15: strict backlog completed; blockers=0')
        check_probe('pods-b-backlog', log)
        check_probe('pods-b-backlog', log.replace(WAIT_B, WAIT_B.replace("'b': None", "'b': 1")))
        for bad in (log.replace('1001', '1'), log.replace("'b': None", "'b': 0"), log.replace(WAIT_B, EMPTY),
                    log.replace('strict', 'observation'), log.replace('blockers=0', 'blockers=1')):
            with self.assertRaises(ValueError):
                check_probe('pods-b-backlog', bad)

    def test_roster(self):
        for size, lane, pooled in ((2, 'b', False), (3, 'a', True), (4, 'b', True)):
            name = f'pods-{lane}-roster-{size}' + ('' if pooled else '-unpooled')
            base = 1000 if lane == 'b' else 0
            ids = list(range(base + 1, base + size + 1))
            views = [EMPTY] if pooled else []
            visits = [f'H15: visit {i} invocation {rid} advanced cursors {i} [{rid}, {ids[-1]}] 0 0 held {ids[:i]}'
                      for i, rid in enumerate(ids * 12, 1)]
            log = '\n'.join([f'H15: strict roster lane={lane} size={size} pooled={pooled} hosts=False', *views,
                             'H15: initial trigger revision/position, registration revision/next source: [0, [], 0, 0]',
                             *visits, f'H15: 12 complete cycles; first full set of holds at visit {size}',
                             f'H15: {lane} Starts {ids} free {8 - size} waiting []', *views,
                             'H15: strict roster completed; blockers=0'])
            check_probe(name, log)
            for bad in (log.replace(visits[-1], visits[0]), log.replace('invocation ', 'invocation 9', 1),
                        log.replace(f'Starts {ids}', 'Starts []'), log.replace(f'at visit {size}', 'at visit 0')):
                with self.assertRaises(ValueError):
                    check_probe(name, bad)

    def test_race(self):
        log = '\n'.join(['H15: strict trial lane=b size=None pooled=True hosts=True', EMPTY, *COLD, EMPTY,
                         'H15: B borrowed a fifth unit with A idle; three units available', EMPTY, WAIT_B, WAIT_B,
                         'H15: eighth unit to a ninth queued on b across repeated process replacements',
                         EMPTY, EMPTY, EMPTY, EMPTY,
                         ('H15: ninth admitted after release; nine exact children and replays; '
                          'no local or common charges'),
                         'H15: strict trial completed; blockers=0'])
        check_probe('hosts-b-trial', log)
        for bad in (log.replace('to a ninth', 'to b ninth'), log.replace(WAIT_B, EMPTY, 1),
                    log.replace('nine exact', 'eight exact'), log.replace('seven dumps', 'six dumps', 1)):
            with self.assertRaises(ValueError):
                check_probe('hosts-b-trial', bad)
