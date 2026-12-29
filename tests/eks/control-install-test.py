"""Offline command/ownership tests. Never invoke a real kubectl."""

from copy import deepcopy
import io
import json
import os
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch
from types import SimpleNamespace


PROGRAM, BUDGET = sys.argv[1:3]
install = runpy.run_path(PROGRAM)['install']
LIMITS = json.loads(Path(BUDGET).read_text())['maxReplicas']
del sys.argv[1:]


def resource(name, kind, **spec):
    return {'kind': kind, 'metadata': {'name': name, 'labels': {'hydra.io/control-scaling': 'cpu-v1'}},
            'spec': spec}


def services(*names, limits=LIMITS):
    items = []
    for name in names:
        dep = resource(name, 'Deployment', selector={'matchLabels': {'app': name}},
                       strategy={'type': 'Recreate' if name.startswith('eval-') else 'RollingUpdate'},
                       template={'spec': {'containers': [{'image': 'old'}]}})
        items.append(dep)
        if name in limits:
            items.append(resource(name, 'HorizontalPodAutoscaler', minReplicas=2, maxReplicas=limits[name],
                                  scaleTargetRef={'apiVersion': 'apps/v1', 'kind': 'Deployment', 'name': name},
                                  metrics=[{'target': 65}]))
            if name.startswith('eval-'):
                items[-1]['spec']['behavior'] = {'scaleDown': {'selectPolicy': 'Disabled'}}
            dep['spec']['minReadySeconds'] = 15
        else:
            dep['spec']['replicas'] = 1 if not limits and name.startswith('eval-') else 2
        if not limits:
            del dep['metadata']['labels']
    return {'kind': 'List', 'items': items}


class Cluster:
    def __init__(self):
        self.deps, self.hpas = {}, {}
        self.orphans = []
        self.writes = []
        self.rollouts = []
        self.pause = False

    def __call__(self, *args, obj=None):
        if args == ('get', 'deployments', '-o', 'json'):
            return {'items': deepcopy(list(self.deps.values()))}
        if args == ('get', 'hpa', '-o', 'json'):
            return {'items': deepcopy(list(self.hpas.values()))}
        if args[:3] == ('get', 'replicasets,pods', '-l'):
            assert args[3] in ('app.kubernetes.io/name=eval-a', 'app.kubernetes.io/name=eval-b')
            return {'items': self.orphans}
        if args == ('create', '-f', '-'):
            assert isinstance(obj, dict)
            name = obj['metadata']['name']
            assert obj['kind'] == 'Deployment' and name not in self.deps
            assert obj['spec']['replicas'] == (1 if name.startswith('eval-') and 'labels' not in obj['metadata'] else 2)
            dep = self.deps[name] = deepcopy(obj)
            dep['metadata']['uid'] = f'uid-{name}'
            dep['spec']['template']['defaulted'] = True
            self.writes.append(('seed', name))
        elif args[:2] == ('patch', 'deployment'):
            name = args[2]
            dep = self.deps[name]
            guard, patch, *scale = json.loads(args[5])
            assert args[3:5] == ('--type=json', '-p')
            assert guard == {'op': 'test', 'path': '/metadata/uid', 'value': dep['metadata']['uid']}
            assert patch['op'] == 'replace' and patch['path'] == '/spec/template'
            template = {**patch['value'], 'defaulted': True}
            if args[6:] == ('--dry-run=server', '-o', 'json'):
                return {'spec': {'template': template}}
            assert not name.startswith('eval-')
            if scale:
                assert 'hydra.io/control-scaling' not in dep['metadata'].get('labels', {})
                assert scale == [{'op': 'test', 'path': '/spec/replicas', 'value': dep['spec']['replicas']},
                                 {'op': 'replace', 'path': '/spec/replicas', 'value': 2}]
                dep['spec']['replicas'] = 2
            dep['spec']['template'] = template
            self.writes.append(('template', name))
        elif args == ('apply', '-f', '-'):
            assert isinstance(obj, dict)
            if obj['kind'] == 'List':
                self.writes.append(('list', obj))
                return
            assert obj['kind'] == 'HorizontalPodAutoscaler'
            if self.pause:
                raise InterruptedError
            name = obj['metadata']['name']
            self.hpas[name] = deepcopy(obj)
            self.writes.append(('hpa', name))
        elif args[:2] == ('rollout', 'status'):
            self.rollouts.append(args[2])
        elif args[:2] != ('wait', '--for=condition=ScalingActive'):
            raise AssertionError(args)


class Installer(unittest.TestCase):
    def setUp(self):
        self.k = Cluster()
        self.evals = services('eval-a', 'eval-b')

    def test_cli_namespace_and_serialization(self):
        command = ['kubectl', '--context', 'example', '-n', 'hydra-fleet']

        def run(argv, **kwargs):
            self.assertEqual(argv[:len(command)], command)
            self.assertTrue(kwargs['check'])
            obj = json.loads(kwargs['input']) if kwargs['input'] else None
            response = self.k(*argv[len(command):], obj=obj)
            self.assertEqual(response is None, kwargs['stdout'] is None)
            return SimpleNamespace(stdout=json.dumps(response))

        settings = json.dumps({'control_cpu_targets': {name: 60 for name in LIMITS}})
        with patch('subprocess.run', run), patch.dict(os.environ, HYDRA_CONTROL=settings):
            for phase, bundle in [('preflight', self.evals), ('apply', self.evals),
                                  ('apply', self.evals), ('apply', services('gateway'))]:
                stream = io.StringIO(json.dumps(bundle))
                with patch.object(sys, 'argv', [PROGRAM, phase, BUDGET, *command]), patch.object(sys, 'stdin', stream):
                    runpy.run_path(PROGRAM, run_name='__main__')
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('seed', 'eval-b'),
                                         ('seed', 'gateway'), ('hpa', 'gateway')])

    def test_interrupted_seed_retry_and_target_upgrade(self):
        for name in LIMITS:
            bundle = services(name)
            self.k.pause = True
            with self.assertRaises(InterruptedError):
                install(self.k, bundle, LIMITS, False)
            self.assertEqual(self.k.writes[-1], ('seed', name))
            self.k.pause = False
            install(self.k, bundle, LIMITS, False)
            live = self.k.deps[name]
            live['spec']['replicas'] = LIMITS[name]
            bundle['items'][0]['spec']['template']['spec']['containers'][0]['image'] = 'new'
            bundle['items'][1]['spec']['metrics'][0]['target'] = 75
            install(self.k, bundle, LIMITS, False)
            self.assertEqual(live['spec']['replicas'], LIMITS[name])
            self.assertEqual(live['spec']['template']['spec']['containers'][0]['image'], 'new')
            self.assertEqual(self.k.hpas[name]['spec']['metrics'], [{'target': 75}])
            self.assertEqual(self.k.writes.count(('seed', name)), 1)

    def test_partial_or_ambiguous_inventory_cannot_authorize_creation(self):
        for kind in ('deployments', 'hpa', 'replicasets,pods'):
            def partial(*args, **kwargs):
                if args[:2] == ('get', kind):
                    return {'metadata': {'continue': 'next-page'}, 'items': []}
                return self.k(*args, **kwargs)

            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, 'Incomplete'):
                install(partial, self.evals, LIMITS, False)
        for duplicate in services('gateway')['items']:
            bundle = services('gateway')
            bundle['items'].append(duplicate)
            with self.assertRaisesRegex(ValueError, 'Ambiguous'):
                install(self.k, bundle, LIMITS, False)
        self.assertFalse(self.k.writes)

    def test_duplicate_live_scaling_objects_never_seed_listeners(self):
        install(self.k, services('gateway'), LIMITS, False)
        self.k.writes.clear()
        for objects in (self.k.deps, self.k.hpas):
            with patch.dict(objects, duplicate=objects['gateway']), self.assertRaisesRegex(ValueError, 'Ambiguous'):
                install(self.k, self.evals, LIMITS, False)
            self.assertFalse(self.k.writes)

    def test_orphaned_replicaset(self):
        self.k.orphans = [{'kind': 'ReplicaSet'}]
        with self.assertRaisesRegex(ValueError, 'orphaned resources'):
            install(self.k, self.evals, LIMITS, False)
        self.assertFalse(self.k.writes)

    def test_listener_replay_never_rolls_or_resizes(self):
        install(self.k, self.evals, LIMITS, True)
        self.assertFalse(self.k.writes)
        install(self.k, self.evals, LIMITS, False)
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('seed', 'eval-b')])
        self.k.writes.clear()
        install(self.k, self.evals, LIMITS, False)
        for count in (1, 3):
            self.k.deps['eval-a']['spec']['replicas'] = count
            with self.assertRaisesRegex(ValueError, 'ownership or scale'):
                install(self.k, self.evals, LIMITS, True)
        self.k.deps['eval-a']['spec']['replicas'] = 2
        self.evals['items'][1]['spec']['template']['spec']['containers'][0]['image'] = 'new'
        for preflight in (True, False):
            with self.assertRaisesRegex(ValueError, 'fenced evaluator'):
                install(self.k, self.evals, LIMITS, preflight)
        self.assertFalse(self.k.writes)

    def test_conflicting_autoscalers_and_foreign_ownership(self):
        bundle = services('gateway', 'scaler', 'staging-cache')
        install(self.k, bundle, LIMITS, False)
        self.assertEqual(list(self.k.hpas), ['gateway'])
        self.k.writes.clear()
        hpa = self.k.hpas['gateway']
        for target in ('eval-a', 'worker-b', 'coordinator', 'scaler'):
            hpa['spec']['scaleTargetRef']['name'] = target
            with self.assertRaisesRegex(ValueError, 'Unexpected autoscaler'):
                install(self.k, self.evals, LIMITS, True)
        hpa['spec']['scaleTargetRef']['name'] = 'gateway'
        with self.assertRaisesRegex(ValueError, 'Unexpected autoscaler'):
            install(self.k, self.evals, {}, True)
        self.k.hpas.clear()
        with self.assertRaisesRegex(ValueError, 'Cannot revert'):
            install(self.k, self.evals, {}, True)
        self.k.deps['gateway']['metadata']['labels'].clear()
        with self.assertRaisesRegex(ValueError, 'ownership or scale'):
            install(self.k, self.evals, LIMITS, True)
        self.assertFalse(self.k.writes)

    def test_external_staging_preflight(self):
        verify = runpy.run_path(PROGRAM)['external_staging']
        key = 'test-1:' + 'A' * 43 + '='
        good = 'https://cache.example.invalid:8443/nix'
        verify(good, key)
        for url in ('http://staging-cache.hydra-fleet.svc.cluster.local:8081',
                    'https://staging-cache', 'https://staging-cache.HYDRA-fleet.:8081',
                    'https://staging-cache.hydra-fleet.svc', 'https://staging-cache.hydra-fleet.svc.cluster',
                    'https://staging-cache.hydra-fleet.svc.private:443', 'https://cache.example@staging-cache',
                    'https://staging-cache%2ehydra-fleet.svc.cluster.local', 'https://cache.example/?x'):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, 'independent HTTPS staging'):
                verify(url, key)
        for invalid in ('', 'test', key[:-1], key[:-2] + 'B=', key + ' '):
            with self.assertRaisesRegex(ValueError, 'Nix public key'):
                verify(good, invalid)

    def test_listener_growth_does_not_reset_scale_or_allow_eviction(self):
        limits = LIMITS | json.loads(Path(BUDGET).read_text())['listenerMax']
        bundle = services('eval-a', 'eval-b', limits=limits)
        install(self.k, bundle, limits, True)
        install(self.k, bundle, limits, False)
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('hpa', 'eval-a'),
                                         ('seed', 'eval-b'), ('hpa', 'eval-b')])
        self.k.deps['eval-a']['spec']['replicas'] = 3
        self.k.writes.clear()
        install(self.k, bundle, limits, False)
        self.assertEqual(self.k.writes, [('hpa', 'eval-a'), ('hpa', 'eval-b')])
        self.assertEqual(self.k.deps['eval-a']['spec']['replicas'], 3)
        self.k.writes.clear()
        for bad in ('Max', 'Min', None):
            for obj in (self.k.hpas['eval-a'], bundle['items'][1]):
                with patch.dict(obj['spec'], behavior={'scaleDown': {'selectPolicy': bad}}):
                    with self.assertRaisesRegex(ValueError, 'Unsafe evaluator scale-down'):
                        install(self.k, bundle, limits, False)
        with self.assertRaisesRegex(ValueError, 'Unexpected autoscaler'):
            install(self.k, self.evals, LIMITS, True)
        with self.assertRaisesRegex(ValueError, 'external staging'):
            install(self.k, services('staging-cache'), limits, False)
        with patch.dict(self.k.deps, {'staging-cache': resource('staging-cache', 'Deployment')}), self.assertRaisesRegex(ValueError, 'external staging'):
            install(self.k, bundle, limits, True)
        self.assertFalse(self.k.writes)

    def test_scaling_active_does_not_prove_rollout(self):
        def scaling(*args, obj=None):
            if args[0] == 'wait':
                self.k.deps['gateway']['spec']['replicas'] = 3
            if args[0] == 'rollout' and self.k.deps['gateway']['spec']['replicas'] == 3:
                raise TimeoutError('only two available')
            return self.k(*args, obj=obj)

        with self.assertRaisesRegex(TimeoutError, 'only two available'):
            install(scaling, services('gateway', 'highs'), LIMITS, False)
        self.assertNotIn('highs', self.k.deps)

    def test_static_control(self):
        fixed = services('eval-a', 'eval-b', limits={})
        install(self.k, fixed, {}, True)
        self.assertFalse(self.k.writes)
        install(self.k, fixed, {}, False)
        self.assertEqual(self.k.rollouts, ['deployment/eval-a', 'deployment/eval-b'])
        self.k.writes.clear()
        install(self.k, fixed, {}, False)
        self.k.deps['eval-b']['spec']['template']['spec']['containers'][0]['image'] = 'changed'
        for preflight in (True, False):
            with self.assertRaisesRegex(ValueError, 'fenced evaluator'):
                install(self.k, fixed, {}, preflight)
        self.assertFalse(self.k.writes)
        install(self.k, services('gateway', 'scaler', limits={}), {}, False)
        self.assertEqual(self.k.rollouts[-2:], ['deployment/gateway', 'deployment/scaler'])
        self.k.deps['gateway']['spec']['replicas'] = 1
        install(self.k, services('gateway', limits={}), {}, False)
        self.assertEqual(self.k.deps['gateway']['spec']['replicas'], 2)
        self.k.deps['eval-a']['spec']['replicas'] = 0
        with self.assertRaisesRegex(ValueError, 'ownership or scale'):
            install(self.k, fixed, {}, True)


if __name__ == '__main__':
    unittest.main()
