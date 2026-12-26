"""Synthetic log controls; no Git, Nix, database, or archived artifacts required."""

import json
import unittest

from cases import PROBES, check_probe, check_strict

EMPTY = "H15: backlog expected {'a': 0, 'b': 0} from A/B {'a': 0, 'b': None} {'a': None, 'b': 0}"
WAIT_B = "H15: backlog expected {'a': 0, 'b': 1} from A/B {'a': 0, 'b': None} {'a': None, 'b': 1}"
COLD = ['H15: not-submitted: missing scheduled trigger; unchanged evidence and seven dumps',
        'H15: budget-b-1: missing grouped realization; unchanged evidence and seven dumps']


class Packaged(unittest.TestCase):
    def test_matrix(self):
        self.assertEqual(list(PROBES)[:3], ['gateway', 'drain', 'basic'])
        self.assertEqual(PROBES['gateway'], {'sharedEvaluation': True, 'gatewayLookup': True})
        self.assertEqual(PROBES['drain'], {'sharedEvaluation': True, 'listenerDrain': True})
        self.assertEqual(PROBES['basic'], {'sharedEvaluation': True})
        self.assertEqual(len(PROBES), 43)
        self.assertEqual(len({json.dumps(p, sort_keys=True) for p in PROBES.values()}), 43)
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
        log = ('server started\nhydra-listener-drain> Listener drain: pending Start and blocked producer both unsafe; '
               'stable idle receipt, stale target refused, replacement delivered the original child, '
               'one released grant, exact replay.\nserver stopped\n')
        check_probe('drain', log)
        for name, text in [('drain', log + 'BLOCKER'), ('drain', log + log), ('drain', log[:80]),
                           ('basic', log), ('gateway', log), ('unknown', log)]:
            with self.assertRaises(ValueError):
                check_probe(name, text)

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


class Diagnostics(unittest.TestCase):
    def test_strict(self):
        rev, tools = '1' * 40, '/example/library/bin'
        lines = [f'Candidate {rev}, tools {tools}', 'server started']
        for n, state in enumerate(('pending:true:0', 'succeeded:false:0', 'succeeded:true:0'), 1):
            lines += [f'Case {n} before: {state}',
                      (f'Case {n} state:held:children first=true succeeded:false:1 '
                       'nextTrue=11/11 final=succeeded:false:1')]
        lines += [f'Multi-page {n}: cursor=129/129, first=succeeded:false:1, after twelve=succeeded:false:1'
                  for n in (4, 5)]
        lines += ['Listener fence: pending=1 active=0 unsafe, later Start refused, existing Begin replayed, drained',
                  'Detached drain: listener removable while original producer remains open; new Start refused',
                  'Detached drain: replacement replayed without relaunch; seal confirmed against original owner',
                  'SetupReceiptRecovery: partial DB refusal and exact setup/attach receipt recovery verified']
        for lane, other in (('a', 'b'), ('b', 'a')):
            pairs = (f'src_{lane} => sr_src_{other}', f'led_{lane} => sr_led_{other}', f'src_{lane} => sr_part_src',
                     f'led_{lane} => sr_part_led', f'src_{lane} => sr_led_{lane}', 'man => sr_part_man')
            lines += [f'{lane} sr_{pair} exit 1 bytes 0 uncaught exception: rejected' for pair in pairs]
            for db in (f'sr_src_{lane}', f'sr_led_{lane}', 'sr_man'):
                lines.append(f'H13 OBSERVATION {lane} {db} => {db}_copy committed receipt replayed on a '
                             'same-history copy with different name and OID')
        lines += ['Verified 12 service redirects; byte-identical receipt replay and eight unchanged database dumps',
                  'H13 six same-history redirects replayed exact receipts; five unchanged copies']
        redirect = 'redirect refused, dumps unchanged; restored route resumed and replayed exactly'
        replacement = 'replacement refused without writes; original resumed once and replayed exactly'
        for lane in 'ab':
            for trial in ('control exact receipt recovered; policy history and trigger present', f'src {redirect}',
                          f'led {redirect}',
                          'history completed missing history and trigger; expansion retained the original policy',
                          ('offline verified inspect/continue refused, dumps unchanged; '
                           'unverified continuation and replay exact'),
                          f'man {redirect}', f'recreate_src {replacement}', f'recreate_led {replacement}'):
                lines.append(f'H13 control {lane}_{trial}')
            if lane == 'a':
                lines.append('H13 control a_lease leased intake refused; dumps unchanged')
        record = 'Control: incident 1 retired=2, identical retry reconciled=2, conflicting proof refused'
        grant = 'Later grant: before=true:no-launch, after=true:no-launch'
        lines += [record, 'Idle replay: before=(some "worker-22-boot-2"), after=(some "worker-22-boot-2")',
                  grant + ', retired=[]', 'Control: a distinct incident retired 303 on the fresh fleet']
        for db in ('restart_idle', 'restart_busy', 'upgrade_idle', 'upgrade_busy'):
            migrated = 'true' if db.startswith('upgrade') else 'false'
            lines += [f'{db} record {record}',
                      (f'{db} reopen Incident: migrated={migrated}, reconciled=301,302, '
                       'conflicts refused, exact retry unchanged'),
                      'Upgrade: replacement gate retained=true']
            if db.endswith('busy'):
                lines.append(grant)
        lines.append("Strict acceptance, observed blockers: {'h12': 0, 'h13': 0, 'h14': 0}")
        log = '\n'.join(lines)
        check_strict(rev, tools, log)
        for old, new in ((rev, rev[:9]), (tools, tools + '-other'), ('129/129', '128/129'), ('Case 3', 'Case 2'),
                         ('exit 1 bytes 0', 'exit 0 bytes 0'), ('a_recreate_led', 'b_recreate_led'),
                         ('without writes', 'after writes'), ('original resumed once', 'original resumed twice'),
                         ('upgrade_idle', 'upgrade_busy'), ('migrated=true', 'migrated=false'), ('retained=true', ''),
                         ('Strict acceptance', 'Historical reproduction'), ('server started', 'BLOCKER')):
            with self.subTest(old=old), self.assertRaises(ValueError):
                check_strict(rev, tools, log.replace(old, new, 1))


class Admission(unittest.TestCase):
    def test_no_summary_only_passes(self):
        from cases import _admission_events, check_admission

        for case in ('takeover', 'activation_setup', 'replan', 'fenced'):
            tag = 'H15' if case == 'takeover' else 'H16'
            lines = [f'{tag} candidate revision, tools /bin', *_admission_events(case)]
            check_admission(case, 'revision', '/bin', '\n'.join(lines))
            for i in range(len(lines)):
                for n in (0, 2):
                    bad = lines[:i] + [lines[i]] * n + lines[i + 1:]
                    with self.subTest(case=case, line=i, n=n), self.assertRaises(ValueError):
                        check_admission(case, 'revision', '/bin', '\n'.join(bad))
