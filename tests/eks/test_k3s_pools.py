"""Host-only controls for the four-slot demo. No cluster or database."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import k3s_pools as pools


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.layout = {f'worker-{p}-{n}': p for p in ('steady', 'burst') for n in (1, 2)}
        self.slots = {name: dict(claimant=str(1000 + i), operation=str(1000000 + i))
                      for name, i in zip(self.layout, [101, 102, 201, 202], strict=True)}
        self.uids = {name: 'uid-' + name for name in self.layout}
        self.deps = []
        for name, pool in self.layout.items():
            labels = {'hydra.io/autoscale': 'true', 'hydra.io/worker': name, 'hydra.io/claimant': self.slots[name]['claimant']}
            self.deps.append(dict(
                metadata=dict(name=name, uid=self.uids[name], labels=labels, generation=1),
                spec=dict(replicas=0, selector=dict(matchLabels=labels), template=dict(
                    metadata=dict(labels=labels), spec=dict(nodeSelector={pools.BUILDER: pool})))))

    def test_cold_requires_every_pin_and_pool(self):
        def check():
            return pools.cold_inventory(self.deps, self.uids, self.slots, self.layout)

        self.assertEqual(check(), dict.fromkeys(self.layout, 1))
        last = self.deps[-1]
        for data, wrong in [(last['metadata'], dict(uid='new')),
                            (last['spec'], dict(replicas=1)),
                            (last['spec']['template']['spec']['nodeSelector'], {pools.BUILDER: 'steady'}),
                            (last['metadata']['labels'], {'hydra.io/claimant': '1'})]:
            with self.subTest(wrong=wrong), patch.dict(data, wrong), self.assertRaises(AssertionError):
                check()
        self.deps.pop()
        with self.assertRaises(AssertionError):
            check()

    def test_consistent_pool_swap_is_not_the_example(self):
        swapped = {name: 'burst' if pool == 'steady' else 'steady' for name, pool in self.layout.items()}
        for dep in self.deps:
            dep['spec']['template']['spec']['nodeSelector'][pools.BUILDER] = swapped[dep['metadata']['name']]
        with self.assertRaises(AssertionError):
            pools.cold_inventory(self.deps, self.uids, self.slots, swapped)

    @patch('k3s_pools.held_slots')
    def test_move_only_an_unused_same_pool_grant(self, held):
        cluster = Mock()
        request = SimpleNamespace(run_id=1001, trigger_id='pooled-b')
        evidence = pools.BuildEvidence(self.slots, {})
        original = [['77', '1101', '1000101', '', '']]
        held.return_value = original
        self.assertEqual(pools.place_b(cluster, evidence, request, self.layout, 'burst'), 0)
        held.return_value = [['77', '1101', '1000101', 'claimed', 'pod']]
        with self.assertRaises(AssertionError):
            pools.place_b(cluster, evidence, request, self.layout, 'steady')
        cluster.kube1.succeed.assert_not_called()
        held.side_effect = [original, [['77', '1201', '1000201', '', '']]]
        cluster.kube1.succeed.return_value = '{"action":"replanned","assignment":1,"claimant":"1201","operation":"1000201"}'
        self.assertEqual(pools.place_b(cluster, evidence, request, self.layout, 'steady'), 1)
        self.assertEqual(evidence.physical, {(1001, 0): pools.ObservedGrant(77, 1000101, 1101, None)})

    @patch('k3s_pools.worker_state')
    @patch('k3s_pools.live_container')
    @patch('k3s_pools.running_builds')
    @patch('k3s_pools.objects')
    @patch('k3s_pools.held_slots')
    def test_match_lane_process_to_labeled_node_and_claim(self, held, objects, jobs, live, state):
        node = 'kube3'
        cluster = Mock(builders={node: Mock()})
        fleet = SimpleNamespace(cluster=cluster, uids=self.uids)
        state.return_value = {'worker-steady-1': ('uid-worker-steady-1', 1)}
        request = SimpleNamespace(run_id=1, lane='a', trigger_id='pooled-a')
        pod = self.deps[0]['spec']['template']
        pod['metadata']['uid'] = 'pod'
        pod['spec']['nodeName'] = node
        pod['status'] = dict(phase='Running')
        replica_owner = dict(kind='ReplicaSet', name='replica', uid='replica-uid', controller=True)
        pod['metadata']['ownerReferences'] = [replica_owner]
        dep_owner = dict(kind='Deployment', name='worker-steady-1', uid=self.uids['worker-steady-1'], controller=True)
        replica = dict(metadata=dict(name='replica', uid='replica-uid', ownerReferences=[dep_owner]))
        objects.side_effect = lambda _, kind, label: {'pods': [pod], 'replicasets': [replica]}[kind]
        held.return_value = [['77', '1101', '1000101', 'claimed', 'pod']]
        jobs.return_value = {node: ('42', 'a')}
        cluster.kube1.succeed.return_value = '{"metadata":{"labels":{"hydra.io/builder":"steady"}}}'

        def check():
            evidence = pools.BuildEvidence(self.slots, {})
            self.assertEqual(pools.observe(fleet, evidence, request, self.layout, 0), 'steady')
            self.assertEqual(evidence.physical, {(1, 0): pools.ObservedGrant(77, 1000101, 1101, 'pod')})

        check()
        live.assert_called_once_with(cluster.builders[node], pod, ('42', 'a'))
        for owner in (replica_owner, dep_owner):
            with self.subTest(kind=owner['kind']), patch.dict(owner, uid='foreign'), \
                    self.assertRaisesRegex(AssertionError, 'owning ' + owner['kind']):
                check()
        for mock, wrong in [(jobs, {node: ('42', 'load-0')}), (jobs, {node: ('42', 'b')}),
                            (held, [['77', '1101', '1000102', 'claimed', 'pod']]),
                            (state, {'worker-steady-1': ('recreated', 1)}),
                            (cluster.kube1.succeed, '{"metadata":{"labels":{"hydra.io/builder":"burst"}}}')]:
            original, mock.return_value = mock.return_value, wrong
            with self.subTest(wrong=wrong), self.assertRaises(AssertionError):
                check()
            mock.return_value = original


if __name__ == '__main__':
    unittest.main()
