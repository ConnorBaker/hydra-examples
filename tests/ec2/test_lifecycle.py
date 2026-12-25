"""No credentials or provider calls. Use the actual eight-slot logical roster."""
import itertools
import json
import os
import unittest
from copy import deepcopy
from types import SimpleNamespace

from lifecycle import Resize, Simulation


class Provider:
    meta = SimpleNamespace(region_name='us-east-2')
    state = 'terminated'
    race = None
    calls = 0

    def inventory(self, instance):
        return dict(region=self.meta.region_name, account='123456789012', instanceId=instance)

    def describe_instances(self, *, InstanceIds):
        instance, = InstanceIds
        self.calls += 1
        if self.race:
            self.race()
        if self.state == 'unknown':
            raise TimeoutError('unavailable')
        item = dict(InstanceId=instance, State=dict(Name=self.state, Code=48 if self.state == 'terminated' else 16))
        return dict(Reservations=[] if self.state == 'absent' else [dict(OwnerId='123456789012', Instances=[item])],
                    ResponseMetadata=dict(HTTPStatusCode=200, RequestId=f'probe-{self.calls}'))


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(os.environ['LIFECYCLE'])
        self.spec['identity'] = dict(account='123456789012', region='us-east-2', scope='scope',
                                     pool='fleet', history='history', wireHistory='wire')
        self.f = Simulation(**self.spec)
        self.epoch = self.f.elect()
        self.ec2 = Provider()
        self.ids = itertools.count(1)

    def plan(self, pool, count, remove=None):
        return Resize(self.epoch, self.f.version, pool, count, remove)

    def arrive(self, index, *, ready=True):
        name, s = list(self.f.seats.items())[index]
        serial = next(self.ids)
        instance, actor = f'i-{serial:017x}', f'{serial:032x}'
        self.f.arrived(s.pool, instance)
        report = dict(claimant=s.claimant, host=name, port=20070, directoryMatches=True, directoryRevision=serial,
                      admitted=actor, live=actor, directoryWorker=actor, routeReachable=True,
                      held=False, action='keepServing')
        proof = self.ec2.inventory(instance) | dict(claimant=s.claimant, invocation=actor, admission=dict(
            status='ok', mode='inspect', epoch=self.epoch, scope='scope', pool='fleet',
            history='history', wireHistory='wire', members=[report]))
        if not ready:
            return name, proof
        self.f.admit(self.epoch, name, proof, True)
        return instance

    def inspect_loss(self, instance):
        report = deepcopy(self.f.bindings[instance]['admission'])
        report['epoch'] = self.epoch
        report['members'][0].update(held=True, live=None, routeReachable=False, action='keepHeld')
        return report

    def execute(self, request, instance):
        grant = self.f.grant(self.epoch, request, instance)
        self.f.claim(grant)
        return grant

    def test_burst_interruption_and_return_to_zero(self):
        f, ep = self.f, self.epoch
        for request in range(10):
            f.submit(request)
            f.submit(request)
        available = ['burst', 'steady']
        self.assertEqual(f.targets(available), dict(burst=4, steady=4))
        for pool, desired in f.targets(available).items():
            f.resize(self.plan(pool, desired))
        instances = [self.arrive(i) for i in range(8)]
        jobs = [self.execute(i, instance) for i, instance in enumerate(instances)]
        self.assertEqual(sum(s.claimed for s in f.seats.values()), 8)
        self.assertEqual(f.pending, {8: 0, 9: 0})
        self.assertEqual(len({j.claimant for j in jobs}), 8)
        for index, group in ((0, 'steady'), (4, 'burst')):
            self.assertEqual(f.lookup(instances[index]).pool, group)
            with self.assertRaises(ValueError):
                f.resize(self.plan(group, 5))
            with self.assertRaises(ValueError):
                f.grant(ep, 8, instances[index])
        lost = instances[4]
        f.warning(ep, lost)
        f.warning(ep, lost)
        f.drain(ep, lost)
        with self.assertRaises(ValueError):
            f.resize(self.plan('burst', 3, lost))
        self.assertEqual(f.lookup(lost).grant, jobs[4])
        f.lost(ep, lost, self.ec2, jobs[4], self.inspect_loss(lost))
        f.warning(ep, lost)  # late notification
        self.assertEqual(f.closed, {jobs[4]: ('claimed', 'probe-1')})
        self.assertEqual(f.pending, {4: 1, 8: 0, 9: 0})
        f.finish(jobs[0])
        retry = self.execute(4, instances[0])
        self.assertEqual(retry.assignment, 1)
        self.assertNotEqual(retry.operation, jobs[4].operation)
        with self.assertRaises(ValueError):
            f.finish(jobs[4])
        instances[4] = self.arrive(4)
        f.finish(retry)
        f.finish(self.execute(8, instances[4]))
        f.finish(self.execute(9, instances[0]))
        for grant in jobs:
            if grant.request not in (0, 4):
                f.finish(grant)
        for request in range(10):
            f.submit(request)
        self.assertEqual(sorted(f.finished), list(range(10)))
        self.assertEqual(f.finished[4], retry)
        self.assertEqual(f.pending, {})
        self.assertEqual(f.targets(available), dict(burst=0, steady=0))
        for instance in instances:
            pool = f.lookup(instance).pool
            f.drain(ep, instance)
            f.resize(self.plan(pool, f.groups[pool].desired - 1, instance))
            f.lost(ep, instance, self.ec2)
        self.assertTrue(all(g.desired == 0 and not g.instances for g in f.groups.values()))
        self.assertFalse(any(s.binding or s.grant or s.claimed for s in f.seats.values()))
        with self.assertRaises(ValueError):
            f.finish(jobs[4])

    def test_spot_unavailable_and_asymmetric_bounds(self):
        pools = self.spec['pools']
        pools['steady'].update(min_nodes=1, warm_workers=2, max_nodes=3)
        self.f = f = Simulation(**self.spec)
        self.epoch = f.elect()
        self.assertEqual(f.targets(['steady']), dict(burst=0, steady=2))
        for request in range(6):
            f.submit(request)
        self.assertEqual(f.targets(['steady']), dict(burst=0, steady=3))
        self.assertEqual(f.targets(['burst', 'steady']), dict(burst=4, steady=2))
        f.resize(self.plan('steady', 3))
        for i in range(3):
            instance = self.arrive(i)
            f.finish(self.execute(i, instance))
            f.finish(self.execute(i + 3, instance))
        self.assertEqual(f.targets(['steady']), dict(burst=0, steady=2))
        f.drain(self.epoch, instance)
        f.resize(self.plan('steady', 2, instance))
        with self.assertRaises(ValueError):
            f.resize(self.plan('steady', 1))
        self.assertEqual(len(f.finished), 6)

    def test_unavailable_minimum_does_not_fulfill_a_request(self):
        self.spec['pools']['burst']['min_nodes'] = 1
        self.f = f = Simulation(**self.spec)
        self.epoch = f.elect()
        f.submit(1)
        self.assertEqual(f.targets(['steady']), dict(burst=1, steady=1))
        self.assertEqual(f.targets(['burst', 'steady']), dict(burst=1, steady=0))
        f.resize(self.plan('steady', 1))
        # A delayed arrival at the Spot minimum may not generate another
        # assignment once the On-Demand worker has taken the request.
        grant = self.execute(1, self.arrive(0))
        late = self.arrive(4)
        with self.assertRaises(ValueError):
            f.grant(self.epoch, 1, late)
        f.finish(grant)
        self.assertEqual(f.targets(['steady']), dict(burst=1, steady=0))

    def test_loss_does_not_require_replacing_idle_spot_capacity(self):
        f, ep = self.f, self.epoch
        f.submit(3)
        f.resize(self.plan('burst', 1))
        instance = self.arrive(4)
        lost = self.execute(3, instance)
        f.lost(ep, instance, self.ec2, lost, self.inspect_loss(instance))
        f.resize(self.plan('steady', 1))
        fallback = self.arrive(0)
        retry = self.execute(3, fallback)
        f.finish(retry)
        self.assertEqual(retry.assignment, 1)
        f.drain(ep, fallback)
        f.resize(self.plan('steady', 0, fallback))
        f.lost(ep, fallback, self.ec2)
        self.assertEqual(f.targets(['steady']), dict(burst=0, steady=0))
        f.resize(self.plan('burst', 0))
        self.assertTrue(all(not g.instances and not g.desired for g in f.groups.values()))
        self.assertEqual(f.finished, {3: retry})

    def test_cancel_only_unfilled_demand(self):
        f = self.f
        f.resize(self.plan('burst', 3))
        f.submit(1)
        first = self.execute(1, self.arrive(4))
        stale = self.plan('burst', 1)
        # A launch in flight must invalidate the unfilled-capacity proof,
        # even if the arriving instance has not yet been admitted.
        _, pending = self.arrive(5, ready=False)
        with self.assertRaisesRegex(ValueError, 'refresh'):
            f.resize(stale)
        with self.assertRaises(ValueError):
            f.resize(self.plan('burst', 1))
        f.resize(self.plan('burst', 2))
        self.assertEqual(f.groups['burst'].instances, {first.instance, pending['instanceId']})
        self.assertEqual(f.lookup(first.instance).grant, first)
        with self.assertRaises(ValueError):
            f.resize(self.plan('burst', 1))
        f.finish(first)

    def test_admission_during_no_show_inventory_observation(self):
        f, ep = self.f, self.epoch
        f.resize(self.plan('steady', 1))
        name, proof = self.arrive(0, ready=False)
        instance = proof['instanceId']
        f.submit(5)
        original = self.ec2.inventory

        def concurrent_admission(key):
            result = original(key)
            f.admit(ep, name, proof, True)
            self.raced = self.execute(5, instance)
            return result

        self.ec2.inventory = concurrent_admission
        with self.assertRaisesRegex(ValueError, 'concurrent change'):
            f.lost(ep, instance, self.ec2)
        self.assertEqual(f.lookup(instance).grant, self.raced)
        self.assertNotIn(5, f.pending)
        self.assertFalse(f.closed)
        with self.assertRaisesRegex(ValueError, 'assignment changed'):
            f.lost(ep, instance, self.ec2)
        f.lost(ep, instance, self.ec2, self.raced, self.inspect_loss(instance))
        self.assertEqual(f.pending, {5: 1})
        self.assertEqual(f.closed[self.raced][0], 'claimed')

    def test_no_show_and_misrouting(self):
        f, ep = self.f, self.epoch
        f.submit(1)
        f.resize(self.plan('steady', 1))
        name, cold = self.arrive(0, ready=False)
        instance = cold['instanceId']
        f.arrived('steady', instance)
        with self.assertRaises(ValueError):
            f.admit(ep, name, cold, False)
        with self.assertRaises(ValueError):
            f.grant(ep, 1, instance)
        with self.assertRaises(ValueError):
            self.arrive(0)
        for k, v in [('live', 'b' * 32), ('admitted', None), ('host', 'other'), ('held', True),
                     ('routeReachable', False), ('directoryMatches', False)]:
            forged = deepcopy(cold)
            forged['admission']['members'][0][k] = v
            with self.subTest(k=k), self.assertRaises(ValueError):
                f.admit(ep, name, forged, True)
        self.ec2.state = 'running'
        with self.assertRaises(ValueError):
            f.lost(ep, instance, self.ec2)
        self.ec2.state = 'terminated'
        f.lost(ep, instance, self.ec2)
        self.assertFalse(f.closed)
        self.assertEqual(f.pending, {1: 0})
        live = self.arrive(0)
        with self.assertRaises(ValueError):
            f.admit(ep, name, cold, True)
        with self.assertRaises(ValueError):
            f.arrived('steady', instance)
        f.finish(self.execute(1, live))

    def test_foreign_deployment_partial_route_and_drain(self):
        f, ep = self.f, self.epoch
        f.resize(self.plan('steady', 1))
        name, proof = self.arrive(0, ready=False)
        instance = proof['instanceId']
        for key in f.identity:
            foreign = deepcopy(proof)
            (foreign if key in foreign else foreign['admission'])[key] = {
                'region': 'us-east-1', 'account': '000000000000'}.get(key, 'other')
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'foreign deployment'):
                f.admit(ep, name, foreign, True)
        f.admit(ep, name, proof, True)
        f.admit(ep, name, proof, True)
        f.submit(7)
        for live in (None, 'f' * 32):
            f.route(ep, instance, live)
            with self.assertRaises(ValueError):
                f.grant(ep, 7, instance)
        f.route(ep, instance, proof['invocation'])
        job = self.execute(7, instance)
        f.route(ep, instance, None)
        f.submit(8)
        self.assertEqual(f.lookup(instance).grant, job)
        f.route(ep, instance, proof['invocation'])
        f.drain(ep, instance)
        f.finish(job)
        with self.assertRaises(ValueError):
            f.grant(ep, 8, instance)
        with self.assertRaises(ValueError):
            f.admit(ep, name, proof, True)
        self.assertEqual(f.pending, {8: 0})

    def test_fence_without_version_change(self):
        stale = self.plan('steady', 2)
        self.epoch = self.f.elect()
        # A check on data version alone would allow a deposed controller.
        self.assertEqual(self.f.version, stale.version)
        with self.assertRaisesRegex(ValueError, 'stale controller'):
            self.f.resize(stale)
        self.f.resize(self.plan('steady', 1))
        self.assertEqual(self.f.groups['steady'].desired, 1)

    def test_partition_and_no_launch(self):
        f, ep = self.f, self.epoch
        f.resize(self.plan('steady', 2))
        old, new = self.arrive(0), self.arrive(1)
        f.submit(9)
        g = f.grant(ep, 9, old)
        current = self.inspect_loss(old)
        for state in ('absent', 'stopped', 'shutting-down', 'unknown', 'running'):
            self.ec2.state = state
            with self.subTest(state=state), self.assertRaises((ValueError, TimeoutError)):
                f.lost(ep, old, self.ec2, g, current)
            self.assertEqual(f.lookup(old).grant, g)
            self.assertNotIn(9, f.pending)
        self.ec2.state = 'terminated'
        f.lost(ep, old, self.ec2, g, current)
        self.assertEqual(f.closed[g][0], 'unused')
        with self.assertRaises(ValueError):
            f.claim(g)
        with self.assertRaises(ValueError):
            f.lost(ep, old, self.ec2, g, current)
        f.finish(self.execute(9, new))
        self.assertEqual(f.finished[9].assignment, 1)

    def test_takeover_unknown_resize_and_stale_completion(self):
        f = self.f
        abandoned = self.plan('steady', 2)
        accepted = self.plan('steady', 1)
        f.resize(accepted)  # provider accepted; discard acknowledgement
        with self.assertRaises(ValueError):
            f.resize(accepted)
        self.epoch = f.elect()
        with self.assertRaises(ValueError):
            f.resize(abandoned)
        self.assertEqual(f.receipts, [accepted])
        instance = self.arrive(0)
        f.submit(10)
        job = self.execute(10, instance)
        lost = self.inspect_loss(instance)
        for k, v in vars(job).items():
            bad = {**vars(job), k: v + 1 if type(v) is int else v + '1'}
            with self.subTest(k=k), self.assertRaises(ValueError):
                f.lost(self.epoch, instance, self.ec2, type(job)(**bad), lost)
        self.assertEqual(self.ec2.calls, 0)
        self.ec2.race = f.elect
        with self.assertRaisesRegex(ValueError, 'stale controller'):
            f.lost(self.epoch, instance, self.ec2, job, lost)
        self.epoch = f.epoch
        self.ec2.race = lambda: f.finish(job)
        with self.assertRaisesRegex(ValueError, 'concurrent change'):
            f.lost(self.epoch, instance, self.ec2, job, lost)
        self.assertFalse(f.closed or f.pending)
        self.assertEqual(f.finished, {10: job})

    def test_warning_loss_and_takeover_permutations(self):
        # One loss via inventory polling, with or without Spot notification.
        for events in itertools.permutations(['warn', 'terminate', 'elect']):
            with self.subTest(events=events):
                self.setUp()
                f = self.f
                f.resize(self.plan('burst', 1))
                instance = self.arrive(4)
                f.submit(1)
                job = self.execute(1, instance)
                for event in events:
                    if event == 'warn':
                        f.warning(self.epoch, instance)
                    elif event == 'elect':
                        self.epoch = f.elect()
                    else:
                        f.lost(self.epoch, instance, self.ec2, job, self.inspect_loss(instance))
                self.assertEqual(f.pending, {1: 1})
                self.assertEqual(f.closed, {job: ('claimed', 'probe-1')})
