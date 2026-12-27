"""Offline refusal tests. exercise.py additionally uses real Pods and gRPC."""
import copy
import json
import unittest
from unittest.mock import patch

from evaluator_surge import Pool, canonical, check_report, ROLE, ROUTE, INTENT, PROOF


AUTH = 'hydra-journal-v1:' + 'a' * 64


def report(i, draining=False, pending=0, producers=0):
    name = 'listener-' + f'{i:032x}'
    quiet = not pending and not producers
    safe = quiet and draining
    return dict(authority=AUTH, epoch=0, listenerInstance=name, quiescent=quiet,
                pendingStarts=pending, activeProducers=producers, draining=draining,
                activeAttempts=[dict(invocation=str(n), attempt='0') for n in range(producers)],
                status='drained' if safe else 'draining' if draining else 'serving',
                safeToRemove=safe, drainReceipt=f'listener-drained-v1:{AUTH}:0:{name}' if safe else None)


def owner(kind, uid):
    return dict(kind=kind, controller=True, uid=uid)


class TestPool(unittest.TestCase):
    def setUp(self):
        self.pool = p = Pool('testing', 'shared', 'config', 'local:v1', 'journal', AUTH, 0, {
            'volume': {'name': 'pg-private'}, 'init': {'name': 'private', 'command': [
                '/bin/install', '-m', '0400', '/source/pg_service.conf', '/source/ca.pem', '/target/'],
                'volumeMounts': []}})
        self.pods = []
        self.live = {}
        self.routes = set()
        for i in range(3):
            uid = str(i)
            if i != 2:
                pod = p.template('floor')
                pod['metadata'].update(namespace=p.namespace, name='pod-' + uid,
                                       ownerReferences=[owner('ReplicaSet', 'floor')])
            else:
                pod = p.surge()
            pod['metadata'].update(uid=uid, resourceVersion='11')
            pod['spec']['nodeName'] = 'node-' + uid
            pod['status'] = dict(phase='Running', containerStatuses=[dict(name='evaluator',
                                 restartCount=0, containerID='container-' + uid, imageID='id',
                                 ready=True, state={'running': {}})])
            self.pods.append(pod)
            self.live[uid] = report(i)
            self.routes.add(uid)
        self.surge = self.pods[2]
        self.cfg = dict(prelaunchAuthority=AUTH, postgresJournal=dict(epoch=0))
        self.deployment = dict(metadata=dict(uid='dep'), spec=dict(replicas=2,
                               selector={'matchLabels': p.selector | {ROLE: 'floor'}}))
        del self.deployment['spec']['selector']['matchLabels'][ROUTE]
        self.rs = dict(metadata=dict(uid='floor', ownerReferences=[owner('Deployment', 'dep')]), spec=dict(replicas=2))
        self.writes = []
        p.command = self.command

    def command(self, *args, **kw):
        if args[0] == 'exec':
            [pod] = [x for x in self.pods if x['metadata']['name'] == args[1]]
            if kw['draining']:
                self.writes.append(args)
            return self.live[pod['metadata']['uid']]
        if args[0] == 'get':
            return {'configmap': dict(immutable=True, metadata=dict(uid='cm'), data={'evaluator.json': canonical(self.cfg)}),
                    'pods': dict(items=self.pods), 'deployment': self.deployment, 'replicasets': dict(items=[self.rs]),
                    'service': dict(metadata=dict(uid='svc'), spec=dict(selector=self.pool.selector, ports=[dict(port=20060, targetPort=20060, protocol='TCP')])),
                    'endpointslices': dict(items=[dict(metadata=dict(ownerReferences=[owner('Service', 'svc')]),
                     ports=[dict(port=20060, protocol='TCP')], endpoints=[dict(conditions=dict(ready=True), targetRef=dict(uid=u)) for u in self.routes])])}[args[1]]
        self.writes.append((args, kw))

    def withdraw(self):
        self.assertEqual(self.pool.step(0), 'withdrawn')
        [(argv, _)] = self.writes
        checks = json.loads(argv[-3])
        self.assertEqual([op['value'] for op in checks[:3]], ['2', '11', 'no'])
        self.surge['metadata']['annotations'] = checks[-1]['value']
        self.surge['metadata']['labels'][ROUTE] = 'no'
        self.writes.clear()
        self.routes.remove('2')

    def test_required_quiescence(self):
        self.withdraw()
        for pending, active in [(0, 1), (1, 0), (1, 1)]:
            self.live['2'] = report(2, True, pending, active)
            self.assertEqual(self.pool.step(0), 'draining')
        self.assertFalse(self.writes)

    def test_never_trust_partial_receipts(self):
        for changes in [dict(activeProducers=1), dict(activeAttempts=[{'invocation': '3', 'attempt': '0'}]),
                        dict(pendingStarts=True), dict(pendingStarts=1), dict(pendingStarts=-1),
                        dict(quiescent=1), dict(safeToRemove=1), dict(epoch=False), dict(epoch=1),
                        dict(status='draining'), dict(authority=AUTH[:-1]+'b'), dict(drainReceipt='fake'),
                        dict(draining=False), dict(listenerInstance='constant')]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                check_report(report(2, True) | changes, AUTH, 0)

    def test_no_draining_until_withdrawn_and_floor_ready(self):
        self.withdraw()
        self.routes.add('2')
        self.assertEqual(self.pool.step(0), 'waiting-routes')
        self.routes.remove('0')
        self.assertEqual(self.pool.step(0), 'waiting-floor')
        self.pods.pop(0)
        self.assertEqual(self.pool.step(0), 'waiting-floor')
        self.assertFalse(self.writes)

    def test_empty_endpoint_slice_is_not_a_floor(self):
        self.withdraw()
        original = self.pool.get
        def empty(kind, *args):
            result = original(kind, *args)
            if kind == 'endpointslices':
                result['items'][0]['endpoints'] = None
            return result
        self.pool.get = empty
        self.assertEqual(self.pool.step(0), 'waiting-floor')
        self.assertFalse(self.writes)

    def test_wrong_service_and_slice_refused(self):
        self.withdraw()
        original = self.pool.get
        for item, field, value in [('service', 'targetPort', 20061), ('service', 'protocol', 'UDP'),
                                   ('endpointslices', 'port', 20061), ('endpointslices', 'protocol', 'UDP')]:
            def changed(kind, *args):
                result = original(kind, *args)
                if kind == item:
                    body = result['spec'] if kind == 'service' else result['items'][0]
                    body['ports'][0][field] = value
                return result
            self.pool.get = changed
            with self.assertRaisesRegex(ValueError, 'wrong (Service|EndpointSlice) binding'):
                self.pool.step(0)
        self.assertFalse(self.writes)

    def test_floor_not_ready_and_pending(self):
        for status in (dict(phase='Pending'), dict(phase='Running'), {},
                       dict(phase='Running', containerStatuses=[dict(ready=False)])):
            self.pods[0]['status'] = status
            self.assertEqual(self.pool.step(0), 'waiting-floor')
        self.assertFalse(self.writes)

    def test_wrong_floor_owner(self):
        self.rs['metadata']['ownerReferences'] = [owner('Deployment', 'wrong')]
        with self.assertRaisesRegex(ValueError, 'wrong floor owner'):
            self.pool.step(0)
        self.assertFalse(self.writes)

    def test_unsupported_lifetimes(self):
        for field in ('managedIets', 'listenerInstance'):
            self.cfg[field] = 'not-local'
            with self.assertRaisesRegex(ValueError, 'immutable, in-process'):
                self.pool.step(0)
            del self.cfg[field]
        for key, value in [('restartPolicy', 'Always'), ('ephemeralContainers', [{'name': 'extra'}])]:
            self.surge['spec'][key] = value
            with self.assertRaisesRegex(ValueError, 'unexpected listener supervision'):
                self.pool.step(0)
            self.surge['spec'] = self.pool.template('surge')['spec'] | dict(nodeName='node-2')
        self.surge['metadata']['ownerReferences'] = [owner('ReplicaSet', 'rogue')]
        with self.assertRaisesRegex(ValueError, 'standalone'):
            self.pool.step(0)
        self.assertFalse(self.writes)

    def test_identity_drift_before_fence(self):
        self.withdraw()
        original = copy.deepcopy(self.surge)
        for key, sub in [('containerID', 'containerStatuses'), ('imageID', 'containerStatuses'), ('nodeName', 'spec')]:
            pod = copy.deepcopy(original)
            data = pod['spec'] if sub == 'spec' else pod['status'][sub][0]
            data[key] += '-changed'
            self.pods[2] = pod
            with self.assertRaisesRegex(ValueError, 'changed withdrawal target'):
                self.pool.step(0)
        self.pods[2] = original
        self.live['2'] = report(3)
        with self.assertRaisesRegex(ValueError, 'wrong evaluator process'):
            self.pool.step(0)
        self.assertFalse(self.writes)

    def test_stale_receipt_or_unknown_intent(self):
        self.withdraw()
        a = self.surge['metadata']['annotations']
        self.live['2'] = report(2, True)
        a[PROOF] = report(1, True)['drainReceipt']
        with self.assertRaisesRegex(ValueError, 'stale drain receipt'):
            self.pool.step(0)
        del a[INTENT]
        with self.assertRaisesRegex(ValueError, 'unowned withdrawal'):
            self.pool.step(0)
        self.assertFalse(self.writes)

    def test_quiet_interval_cannot_follow_replacement(self):
        with patch('evaluator_surge.time.monotonic', side_effect=(1., 121., 122., 183.)):
            self.assertEqual(self.pool.step(), 'cooling')
            self.live['2'] = report(3)
            self.assertEqual(self.pool.step(), 'cooling')
            self.assertEqual(self.pool.step(), 'cooling')
            self.assertFalse(self.writes)
            self.assertEqual(self.pool.step(), 'withdrawn')

    def test_delete_has_both_preconditions(self):
        self.withdraw()
        self.live['2'] = report(2, True)
        self.surge['metadata']['annotations'][PROOF] = self.live['2']['drainReceipt']
        self.assertEqual(self.pool.step(), 'deleting')
        [(argv, options)] = self.writes
        self.assertEqual(argv, ('delete', '--raw', '/api/v1/namespaces/testing/pods/shared-surge', '-f', '-'))
        self.assertEqual(options['body']['preconditions'], {'uid': '2', 'resourceVersion': '11'})


if __name__ == '__main__':
    unittest.main()
