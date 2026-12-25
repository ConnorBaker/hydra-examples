"""Disposable PostgreSQL election and asynchronous provider, no network clients."""
from copy import deepcopy
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import psycopg2

from elected import Controller, cold_demand, install
from simulated_provider import Provider


class Takeover(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(Path(os.environ['WORKLOAD']).read_text())
        s = json.loads(os.environ['LIFECYCLE'])
        roster = s['roster']
        slots = {slot['claimant']: dict(host=name, port=20070, operation=slot['operation'],
                                       pool=roster['poolFor'][name]) for name, slot in roster['slots'].items()}
        self.assertEqual(self.data['queued'], dict(waiting=10, held=[], assignments=[]))
        self.assertEqual(self.data['placed']['waiting'], 2)
        self.assertEqual(self.data['placed']['held'], sorted([key, v['operation']] for key, v in slots.items()))
        groups = {n: dict(p, arn=f'group-id-{n}', zones=['us-east-2a', 'us-east-2b']) for n, p in s['pools'].items()}
        self.config = dict(groups=groups, slots=slots, identity=dict(history='h', wireHistory='w', scope='s', pool='p'),
                           account='123456789012', region='us-east-2')
        self.provider = Provider(deepcopy(groups))
        self.view = dict(queue=cold_demand(self.data['queued']), available=['burst', 'steady'], drains={})
        self.admin = self.connect()
        with self.admin, self.admin.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS intent, owner')
        install(self.admin, self.config)
        self.first = Controller(self.connect(), self.config)
        self.peer = Controller(self.connect(), self.config)
        self.assertTrue(self.first.elect())
        self.assertFalse(self.peer.elect())

    def connect(self):
        db = psycopg2.connect(dbname='experiment', connect_timeout=5)
        self.addCleanup(db.close)
        return db

    def evidence(self):
        with self.admin, self.admin.cursor() as cur:
            cur.execute('SELECT epoch,command,receipt FROM intent ORDER BY epoch, command')
            return cur.fetchall()

    def run_step(self, controller):
        return controller.step(self.provider, lambda: self.view)

    def released(self, timeout='3s'):
        # Closing libpq is not a server-side acknowledgement. Wait for the
        # actual advisory lock, not a fixed delay or a second election. The
        # independent observer drops its transaction lock on commit.
        with self.admin, self.admin.cursor() as cur:
            cur.execute('SET LOCAL lock_timeout = %s', (timeout,))
            cur.execute('SELECT pg_advisory_xact_lock(52560)')

    def takeover(self):
        self.first.db.close()
        self.released()
        self.assertTrue(self.peer.elect())
        self.assertGreater(self.peer.epoch, self.first.epoch)

    def test_controller_lock_must_really_be_released(self):
        with self.assertRaises(psycopg2.errors.LockNotAvailable):
            self.released('100ms')
        self.assertFalse(self.peer.elect())
        self.assertIsNone(self.peer.epoch)
        self.assertFalse(self.evidence())
        self.assertFalse(self.provider.sent)
        self.takeover()
        self.assertEqual(self.peer.epoch, 2)

    def test_takeover_during_partial_placement(self):
        partial, placed = self.data['partial'], self.data['placed']
        self.assertTrue(0 < len(partial['held']) < 8)
        self.assertEqual(self.run_step(self.first), 'confirmed')
        self.view['queue'] = cold_demand(partial, previous=self.data['queued'])
        self.assertEqual(self.run_step(self.first), 'confirmed')
        self.takeover()
        self.assertEqual(self.run_step(self.peer), 'idle')
        # Same charged claimants and operations, different request mapping.
        swapped = deepcopy(placed)
        a, b = sorted(swapped['assignments'], key=lambda row: row not in partial['assignments'])[:2]
        a[0], b[0] = b[0], a[0]
        with self.assertRaisesRegex(ValueError, 'changed cold assignment'):
            cold_demand(swapped, previous=partial)
        self.view['queue'] = cold_demand(placed, previous=partial)
        self.assertEqual(self.run_step(self.peer), 'idle')
        self.assertEqual(len(self.provider.sent), 2)
        self.assertEqual(self.data, json.loads(Path(os.environ['WORKLOAD']).read_text()))

    def test_delayed_resize_across_takeover(self):
        with self.assertRaisesRegex(ValueError, 'not elected'):
            self.run_step(self.peer)
        self.provider.auto = False
        with self.assertRaises(TimeoutError):
            self.run_step(self.first)
        self.takeover()
        # Even seeing the target is not proof that the old call cannot
        # still land. A counterexample: temporarily report a matching four.
        for desired in (4, 0):
            with patch.dict(self.provider.groups['burst'], desired=desired):
                with self.assertRaisesRegex(ValueError, 'outcome unknown'):
                    self.run_step(self.peer)
        self.assertEqual(len(self.provider.sent), 1)
        self.assertEqual(self.evidence(), [(1, self.provider.sent[0][1], None)])
        self.provider.deliver()
        self.assertEqual(self.run_step(self.peer), 'confirmed')
        self.provider.auto = True
        self.assertEqual(self.run_step(self.peer), 'confirmed')
        self.view['queue'] = cold_demand(self.data['placed'], previous=self.data['queued'])
        self.assertEqual(self.run_step(self.peer), 'idle')
        self.assertEqual([(e, cmd['group'], cmd['desired']) for e, cmd, _ in self.evidence()],
                         [(1, 'burst', 4), (2, 'steady', 4)])
        self.assertEqual(len(self.provider.sent), 2)

    def test_disconnect_after_send_before_confirmation(self):
        send = self.provider.send

        def lose_session(ticket, command):
            self.assertEqual(self.evidence(), [(1, command, None)])
            send(ticket, command)
            self.takeover()

        with patch.object(self.provider, 'send', lose_session), self.assertRaises(psycopg2.InterfaceError):
            self.run_step(self.first)
        self.assertIsNone(self.evidence()[0][2])
        ticket, command = self.provider.sent[0]
        for change in ({'command': dict(command, desired=1)}, {'ticket': 'foreign'}, {'complete': False}):
            with patch.dict(self.provider.completed[ticket], change), self.assertRaisesRegex(ValueError, 'unknown'):
                self.run_step(self.peer)
        with patch.dict(self.provider.groups['burst'], desired=1), self.assertRaisesRegex(ValueError, 'not confirmed'):
            self.run_step(self.peer)
        self.assertEqual(self.run_step(self.peer), 'confirmed')
        self.assertEqual(len(self.provider.sent), 1)
        self.assertEqual(self.evidence()[0][2], self.provider.completed[ticket])

    def test_unsent_intent_cannot_be_silently_cancelled(self):
        with patch.object(self.provider, 'send', side_effect=OSError), self.assertRaises(OSError):
            self.run_step(self.first)
        self.takeover()
        self.view['queue'] = dict(waiting=0, held=[])
        with self.assertRaisesRegex(ValueError, 'outcome unknown'):
            self.run_step(self.peer)
        self.assertIsNone(self.evidence()[0][2])
        self.assertFalse(self.provider.sent)

    def test_change_of_lease_during_observation(self):
        self.first.db.close()
        self.released()
        other = Controller(self.connect(), self.config | {'region': 'us-east-1'})
        with self.assertRaisesRegex(ValueError, 'incompatible'):
            other.elect()
        self.assertTrue(self.peer.elect())
        # No reconnect or command using the old owner's epoch.
        stale = Controller(self.connect(), self.config)
        stale.epoch = self.first.epoch
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.run_step(stale)
        self.assertFalse(self.evidence())
        self.assertFalse(self.provider.sent)

    def test_stale_capacity_after_confirmation(self):
        self.assertEqual(self.run_step(self.first), 'confirmed')
        self.takeover()
        with patch.dict(self.provider.groups['burst'], desired=0):
            with self.assertRaisesRegex(ValueError, 'provider capacity diverged'):
                self.run_step(self.peer)
        self.assertEqual(len(self.provider.sent), 1)
        self.assertEqual(self.run_step(self.peer), 'confirmed')
        self.assertEqual(len(self.provider.sent), 2)

    def test_reappearing_retired_target_after_confirmation(self):
        self.run_step(self.first)
        self.run_step(self.first)
        self.fill()
        group = self.provider.groups['burst']
        removed = group['instances'][0]
        self.view['queue'] = dict(waiting=0, held=[])
        self.assertEqual(self.run_step(self.first), 'confirmed')
        self.takeover()
        # Same count, but one retired ID instead of its surviving sibling.
        with patch.dict(group, instances=[removed, *group['instances'][1:]]):
            with self.assertRaisesRegex(ValueError, 'retired instance'):
                self.run_step(self.peer)
        self.assertEqual(len(self.provider.sent), 3)

    def test_capacity_inventory_and_fallback(self):
        steady = self.provider.groups['steady']
        for change in (dict(arn='wrong'), dict(max_nodes=10), dict(zones=['wrong']), dict(capacity_type='SPOT'),
                       dict(desired=6), dict(desired=1, instances=[dict(id='i', zone='us-east-2b', protected=False)])):
            with patch.dict(steady, change), self.assertRaises(ValueError):
                self.run_step(self.first)
        claimed = self.data['placed']['held'][0]
        for held in ([claimed, claimed], [[claimed[0], 'different']]):
            with patch.dict(self.view['queue'], held=held), self.assertRaisesRegex(ValueError, 'grant'):
                self.run_step(self.first)
        self.assertFalse(self.provider.sent)
        self.view['available'] = ['steady']
        self.assertEqual(self.run_step(self.first), 'confirmed')
        self.assertEqual(self.run_step(self.first), 'idle')
        self.assertEqual([g['desired'] for g in (steady, self.provider.groups['burst'])], [4, 0])

    def fill(self):
        for serial, (claimant, slot) in enumerate(self.config['slots'].items(), 1):
            instance, actor = f'i-{serial:017x}', f'{serial:032x}'
            group = self.provider.groups[slot['pool']]
            group['instances'].append(dict(id=instance, zone=group['zones'][serial % 2], protected=True))
            old = dict(claimant=claimant, host=slot['host'], port=slot['port'], held=False,
                       admitted=actor, directoryMatches=True, directoryRevision=1, directoryWorker=actor,
                       live=actor, routeReachable=True, action='keepServing')
            # All logical routes must be observed, even in this synthetic
            # provider. Peers are explicitly absent in this isolated sample.
            peers = [dict(claimant=c, host=v['host'], port=v['port'], directoryWorker=None, live=None,
                          admitted=None, directoryMatches=False, routeReachable=False)
                     for c, v in self.config['slots'].items() if c != claimant]
            report = dict(self.config['identity'], mode='inspect', status='ok', members=[old, *peers])
            binding = dict(region='us-east-2', account='123456789012', instanceId=instance,
                           invocation=actor, claimant=claimant, admission=report)
            now = dict(old, admitted=None, directoryMatches=False, drainRequested=True, action='waitClosed')
            self.view['drains'][instance] = (binding, dict(report, members=[now, *peers]))

    def full_group(self):
        self.run_step(self.first)
        self.run_step(self.first)
        self.fill()
        self.view['queue'] = dict(waiting=0, held=[])
        return [i['id'] for i in self.provider.groups['burst']['instances']]

    def test_single_pass_reader_cannot_remove_charged_target(self):
        target = self.full_group()[0]
        binding, _ = self.view['drains'][target]
        key = binding['claimant']
        self.view['queue']['held'] = iter([[key, self.config['slots'][key]['operation']]])
        with self.assertRaisesRegex(ValueError, 'charged'):
            self.run_step(self.first)
        self.assertEqual(len(self.provider.sent), 2)

    def test_conflicting_drains_cannot_remove_even_one_target(self):
        first, second, *_ = self.full_group()
        binding, current = self.view['drains'][first]
        self.view['drains'][second] = (dict(binding, instanceId=second), current)
        with self.assertRaisesRegex(ValueError, 'conflicting drains'):
            self.run_step(self.first)
        self.assertEqual(len(self.provider.sent), 2)

    def test_same_invocation_cannot_authorize_a_second_decrease(self):
        first, second, *_ = self.full_group()
        binding, current = self.view['drains'][first]
        self.assertEqual(self.run_step(self.first), 'confirmed')
        self.takeover()
        self.view['drains'] = {second: (dict(binding, instanceId=second), current)}
        with self.assertRaisesRegex(ValueError, 'retired invocation'):
            self.run_step(self.peer)
        self.assertEqual(len(self.provider.sent), 3)

    def test_partial_or_shared_route_blocks_removal(self):
        first = self.full_group()[0]
        binding, report = self.view['drains'][first]
        for source in (report, binding['admission']):
            peer = source['members'][1]
            with patch.dict(source, members=source['members'][:-1]), self.assertRaisesRegex(ValueError, 'incomplete'):
                self.run_step(self.first)
            with patch.dict(peer, live=binding['invocation']), self.assertRaisesRegex(ValueError, 'shared'):
                self.run_step(self.first)
            with patch.dict(peer, directoryWorker='other'), self.assertRaisesRegex(ValueError, 'indeterminate'):
                self.run_step(self.first)
        self.assertEqual(len(self.provider.sent), 2)

    def test_frozen_closed_peer_requires_independent_route_evidence(self):
        target = self.full_group()[0]
        binding, report = self.view['drains'][target]
        positive = [b['admission']['members'][0] for b, _ in self.view['drains'].values()]
        binding['admission']['members'] = deepcopy(positive)
        closed = [dict(m, admitted=None, directoryMatches=False, drainRequested=True,
                       directoryDraining=False, action='waitClosed') for m in positive]
        report['members'] = closed
        peer = next(m for m in closed if m['claimant'] != binding['claimant'])
        peer.update(live=None, routeReachable=False)
        self.view['drains'] = {target: (binding, report)}
        with self.assertRaisesRegex(ValueError, 'indeterminate'):
            self.run_step(self.first)
        rows = [[m['claimant'], 'test-journal', 1, m['admitted'], m['host'], m['port'], False] for m in positive]
        for altered in (rows[:-1], rows + [rows[0]], [rows[0]] * len(rows)):
            with patch.dict(self.view, directory=(rows, altered)), self.assertRaises(ValueError):
                self.run_step(self.first)
            with patch.dict(self.view, directory=(altered, altered)), self.assertRaises(ValueError):
                self.run_step(self.first)
        for i, change in enumerate(('different', 'foreign', 2, 'wrong', 'wrong', 47, True)):
            altered = deepcopy(rows)
            next(row for row in altered if row[0] == peer['claimant'])[i] = change
            with patch.dict(self.view, directory=(rows, altered)), self.assertRaises(ValueError):
                self.run_step(self.first)
            # Even two identical reads of a wrong route are not sufficient.
            # Journal continuity is established by the original trusted cut.
            if i != 1:
                with patch.dict(self.view, directory=(altered, altered)), self.assertRaises(ValueError):
                    self.run_step(self.first)
        self.view['directory'] = (rows, deepcopy(rows))
        for change in (dict(drainRequested=False), dict(held=True), dict(live=binding['invocation']),
                       dict(directoryRevision=2), dict(directoryDraining=True), dict(admitted=peer['directoryWorker'])):
            with patch.dict(peer, change), self.assertRaises(ValueError):
                self.run_step(self.first)
        self.assertEqual(len(self.provider.sent), 2)
        self.assertEqual(self.run_step(self.first), 'confirmed')
        self.assertEqual(self.provider.sent[2][1]['instanceId'], target)

    def test_missing_survivor_during_inherited_scale_in(self):
        target = self.full_group()[0]
        self.provider.state = 'running'
        with self.assertRaisesRegex(ValueError, 'termination not confirmed'):
            self.run_step(self.first)
        sent = deepcopy(self.provider.sent)
        self.assertEqual(len(sent), 3)
        ticket, command = sent[-1]
        self.assertEqual(command['instanceId'], target)
        self.takeover()
        self.provider.state = 'terminated'
        for pool in ('burst', 'steady'):
            group = self.provider.groups[pool]
            survivor, *others = group['instances']
            replacement = dict(survivor, id='i-99999999999999999')
            different_zone = dict(survivor, zone=next(z for z in group['zones'] if z != survivor['zone']))
            for observed in [others, [replacement, *others], [different_zone, *others]]:
                with self.subTest(pool=pool, observed=observed):
                    with patch.dict(group, instances=observed), self.assertRaisesRegex(ValueError, 'survivor'):
                        self.run_step(self.peer)
                    self.assertEqual(self.provider.sent, sent)
                    self.assertEqual([c for _, c, r in self.evidence() if not r], [command])
        # Reordering the identical surviving inventory must not block a
        # positive, correlated confirmation or send a second command.
        for group in self.provider.groups.values():
            group['instances'].reverse()
        self.assertEqual(self.run_step(self.peer), 'confirmed')
        self.assertEqual(self.provider.sent, sent)
        self.assertEqual([r['ticket'] for _, _, r in self.evidence() if r and r['command'] == command], [ticket])

    def test_new_arrival_does_not_replace_a_known_survivor(self):
        self.assertEqual(self.run_step(self.first), 'confirmed')
        burst = self.provider.groups['burst']
        original = dict(id='i-00000000000000001', zone=burst['zones'][0], protected=True)
        late = dict(original, id='i-00000000000000002')
        burst['instances'].append(original)
        self.provider.auto = False
        with self.assertRaises(TimeoutError):
            self.run_step(self.first)
        self.takeover()
        self.provider.deliver()
        with patch.dict(burst, instances=[late]), self.assertRaisesRegex(ValueError, 'survivor'):
            self.run_step(self.peer)
        burst['instances'].append(late)
        self.assertEqual(self.run_step(self.peer), 'confirmed')
        with patch.dict(burst, instances=[original]), self.assertRaisesRegex(ValueError, 'survivor'):
            self.run_step(self.peer)
        self.assertEqual(self.run_step(self.peer), 'idle')
        self.assertEqual(len(self.provider.sent), 2)

    def test_targeted_removal_and_late_confirmation(self):
        self.run_step(self.first)
        self.run_step(self.first)
        self.view['queue'] = dict(waiting=0, held=[])
        with self.assertRaisesRegex(ValueError, 'positively drained'):
            self.run_step(self.first)  # No unbounded or generic decrease.
        self.fill()
        target = self.provider.groups['burst']['instances'][0]['id']
        binding, report = self.view['drains'][target]
        for field, change in [('live', None), ('drainRequested', False), ('held', True), ('directoryRevision', 2),
                              ('admitted', binding['invocation']), ('host', 'another')]:
            with patch.dict(report['members'][0], {field: change}), self.assertRaises(ValueError):
                self.run_step(self.first)
        key = binding['claimant']
        with patch.dict(self.view['queue'], held=[[key, self.config['slots'][key]['operation']]]):
            with self.assertRaisesRegex(ValueError, 'charged'):
                self.run_step(self.first)
        self.assertEqual(len(self.provider.sent), 2)
        self.provider.state = 'running'
        with self.assertRaisesRegex(ValueError, 'termination not confirmed'):
            self.run_step(self.first)
        self.takeover()
        with self.assertRaisesRegex(ValueError, 'termination not confirmed'):
            self.run_step(self.peer)
        self.assertEqual(len(self.provider.sent), 3)
        self.provider.state = 'terminated'
        for _ in range(8):
            self.assertEqual(self.run_step(self.peer), 'confirmed')
        self.assertEqual(self.run_step(self.peer), 'idle')
        removals = [cmd['instanceId'] for _, cmd in self.provider.sent if 'instanceId' in cmd]
        self.assertCountEqual(removals, self.view['drains'].keys())
        self.assertEqual(len(self.evidence()), 10)
        for _, cmd, receipt in self.evidence():
            self.assertEqual(receipt['command'], cmd)
            if 'instanceId' in cmd:
                self.assertEqual(receipt['termination']['instanceId'], cmd['instanceId'])
        self.assertTrue(all(not g['instances'] and not g['desired'] for g in self.provider.groups.values()))


if __name__ == '__main__':
    unittest.main()
