"""Offline command/ownership tests. Never invoke real kubectl or Helm."""

import io
import json
import os
import runpy
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROGRAM, BUDGET = sys.argv[1:3]
control = runpy.run_path(PROGRAM)
capacity = json.loads(Path(BUDGET).read_text())
LIMITS = capacity['maxReplicas']
del sys.argv[1:]


def resource(name, kind, **spec):
    meta = {'name': name, 'namespace': 'hydra-fleet', 'labels': {'hydra.io/control-scaling': 'cpu-v1'}}
    return {'apiVersion': 'v1', 'kind': kind, 'metadata': meta, 'spec': spec}


def services(*names, limits=LIMITS):
    items, supporting = [], []
    for name in names:
        evaluator = name.startswith('eval-')
        dep = resource(name, 'Deployment', selector={'matchLabels': {'app': name}},
                       strategy={'type': 'Recreate' if evaluator else 'RollingUpdate'},
                       template={'spec': {'containers': [{'image': 'old'}]}})
        items.append(dep)
        if name in limits:
            items.append(resource(name, 'HorizontalPodAutoscaler', minReplicas=2, maxReplicas=limits[name],
                                  scaleTargetRef={'apiVersion': 'apps/v1', 'kind': 'Deployment', 'name': name},
                                  metrics=[{'target': 65}]))
            if evaluator:
                items[-1]['spec']['behavior'] = {'scaleDown': {'selectPolicy': 'Disabled'}}
            dep['spec']['minReadySeconds'] = 15
        else:
            dep['spec']['replicas'] = 1 if not limits and evaluator else 2
        if not limits:
            del dep['metadata']['labels']
        if name not in ('highs', 'staging-cache'):
            supporting.append({'apiVersion': 'v1', 'kind': 'ConfigMap',
                               'metadata': {'name': name + '-1234567890', 'namespace': 'hydra-fleet'},
                               'immutable': True, 'data': {'config': 'public'}})
        if limits or not evaluator:
            supporting.append(resource(name, 'PodDisruptionBudget'))
    return {'kind': 'List', 'items': items + supporting}


class Cluster:
    def __init__(self, *, release_state='deployed', status_override=None):
        self.deps, self.hpas, self.objects = {}, {}, {}
        self.releases, self.history = {}, {}
        self.events, self.writes, self.rollouts = [], [], []
        self.orphans = []
        self.pause = False
        self.release_state = release_state
        self.status_override = status_override or {}  # status may disagree with the stored release

    def helm(self, *args, obj=None):
        ns = 'hydra-fleet'
        if args == ('list', '--max', '0', '-o', 'json'):
            return [{'name': name, 'namespace': ns, 'revision': str(status['version']),
                     'chart': 'hydra-grouped-0.1.0', 'status': status['info']['status']}
                    for name, status in self.releases.items()]
        if args[0] == 'history':
            assert args[2] == '--max' and int(args[3]) > 0 and args[4:] == ('-o', 'json')
            if args[1] not in self.history:
                return None
            return deepcopy(self.history[args[1]][-int(args[3]):])
        if args[:2] == ('get', 'metadata'):
            status = self.releases[args[2]]
            return {'name': args[2], 'namespace': ns, 'chart': 'hydra-grouped', 'version': '0.1.0',
                    'revision': status['version'], 'status': status['info']['status']}
        if args[0] == 'status':
            return deepcopy(self.releases[args[1]] | self.status_override)
        verb, release, chart, *flags = args
        assert chart == '/chart' and release == 'hydra-' + obj['component']
        assert verb == ('upgrade' if release in self.releases else 'install')
        if verb == 'upgrade':
            assert flags.pop(0) == '--reset-values'
        assert flags == ['--server-side=true', '--no-hooks', '--wait=hookOnly', '--timeout=600s', '--values', '-']
        self.events.append((verb, obj['component']))
        manifest = ''
        for item in deepcopy(obj['resources']):
            kind, meta = item['kind'], item['metadata']
            name = meta['name']
            assert kind not in ('Namespace', 'Secret', 'Pod')
            if kind == 'ConfigMap':
                meta['annotations'] = {'helm.sh/resource-policy': 'keep'}
            manifest += '---\n# Source: hydra-grouped/templates/release.yaml\n' + json.dumps(item) + '\n'
            meta.setdefault('labels', {})['app.kubernetes.io/managed-by'] = 'Helm'
            meta.setdefault('annotations', {}).update({'meta.helm.sh/release-name': release,
                                                      'meta.helm.sh/release-namespace': ns})
            if kind == 'Deployment':
                assert not obj.get('externalScale') and not name.startswith('eval-')
                assert item['spec']['replicas'] == 2
                if name in self.deps:
                    assert meta['uid'] == self.deps[name]['metadata']['uid']
                    assert self.deps[name]['spec']['replicas'] == 2
                else:
                    assert 'uid' not in meta
                item['spec']['template']['defaulted'] = True
                self.deps[name] = item
                self.writes.append(('fixed', name))
            elif kind == 'HorizontalPodAutoscaler':
                assert len(obj['resources']) == 1 and obj['component'] == name + '-scale'
                assert self.rollouts[-1] == 'deployment/' + name
                if self.pause:
                    raise InterruptedError
                self.hpas[name] = item
                self.writes.append(('hpa', name))
            else:
                self.objects[kind, name] = item
            meta['uid'] = 'uid-' + name
        revision = self.releases.get(release, {}).get('version', 0) + 1
        rows = self.history.setdefault(release, [])
        if rows:
            rows[-1]['status'] = 'superseded'
        rows.append({'revision': revision, 'chart': 'hydra-grouped-0.1.0', 'status': 'deployed'})
        self.releases[release] = {'name': release, 'namespace': ns, 'version': revision, 'apply_method': 'ssa',
                                  'info': {'status': self.release_state}, 'config': deepcopy(obj), 'manifest': manifest}

    def __call__(self, *args, obj=None):
        if args == ('get', 'secrets', '--field-selector=type=helm.sh/release.v1', '-o', 'json'):
            return {'items': [{'metadata': {'name': name}} for name in self.history]}
        if args == ('get', 'deployments', '-o', 'json'):
            return {'items': deepcopy(list(self.deps.values()))}
        if args == ('get', 'configmaps', '-o', 'json'):
            return {'items': [deepcopy(o) for (kind, _), o in self.objects.items() if kind == 'ConfigMap']}
        if args == ('get', 'hpa', '-o', 'json'):
            return {'items': deepcopy(list(self.hpas.values()))}
        if args[:3] == ('get', 'replicasets,pods', '-l'):
            assert args[3] in ('app.kubernetes.io/name=eval-a', 'app.kubernetes.io/name=eval-b')
            return {'items': self.orphans}
        if args[0] == 'get':
            inventory = [*self.deps.values(), *self.hpas.values(), *self.objects.values()]
            return {'items': [deepcopy(o) for o in inventory if o['kind'].lower() in args[1].split(',')]}
        if args == ('create', '-f', '-', '-o', 'json'):
            assert isinstance(obj, dict)
            name = obj['metadata']['name']
            assert obj['kind'] == 'Deployment' and name not in self.deps
            assert obj['spec']['replicas'] == (1 if name.startswith('eval-') and 'labels' not in obj['metadata'] else 2)
            dep = self.deps[name] = deepcopy(obj)
            dep['metadata']['uid'] = f'uid-{name}'
            dep['spec']['template']['defaulted'] = True
            assert self.releases['hydra-' + name]['config']['externalScale']
            self.writes.append(('seed', name))
            self.events.append(('seed', name))
            return deepcopy(dep)
        elif args[:2] == ('patch', 'deployment'):
            name = args[2]
            dep = self.deps[name]
            guard, patch, *scale = json.loads(args[5])
            assert args[3:5] == ('--type=json', '-p')
            assert guard == {'op': 'test', 'path': '/metadata/uid', 'value': dep['metadata']['uid']}
            if scale:
                assert not name.startswith('eval-') and name not in self.hpas
                assert [patch, *scale] == [{'op': 'test', 'path': '/spec/replicas', 'value': dep['spec']['replicas']},
                                          {'op': 'replace', 'path': '/spec/replicas', 'value': 2}]
                dep['spec']['replicas'] = 2
                self.writes.append(('repair', name))
                return
            assert patch['op'] == 'replace' and patch['path'] == '/spec/template'
            template = {**patch['value'], 'defaulted': True}
            if args[6:] == ('--dry-run=server', '-o', 'json'):
                return {'spec': {'template': template}}
            assert not name.startswith('eval-')
            assert self.releases['hydra-' + name]['config']['externalScale']
            dep['spec']['template'] = template
            self.writes.append(('template', name))
        elif args[:2] == ('rollout', 'status'):
            self.rollouts.append(args[2])
            self.events.append(('rollout', args[2]))
        elif args[:2] == ('wait', '--for=condition=ScalingActive'):
            self.events.append(('active', args[2]))
        else:
            raise AssertionError(args)


class Installer(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, HYDRA_GROUPED_CHART='/chart'))
        self.k = Cluster()
        self.evals = services('eval-a', 'eval-b')

    def install(self, bundle, limits=LIMITS, *, preflight=False, kube=None, helm=None):
        control['install'](kube or self.k, bundle, limits, preflight, helm or self.k.helm)

    def test_cli_namespace_and_serialization(self):
        command = ['kubectl', '--context', 'example', '-n', 'hydra-fleet']
        helm = ['helm', '--kube-context', 'example', '-n', 'hydra-fleet']

        def run(argv, **kwargs):
            self.assertTrue(kwargs['check'])
            obj = json.loads(kwargs['input']) if kwargs['input'] else None
            is_helm = argv[0] == 'helm'
            prefix = helm if is_helm else command
            self.assertEqual(argv[:len(prefix)], prefix)
            args = argv[len(prefix):]
            if is_helm:
                if command[0] == 'k3s':
                    self.assertEqual(kwargs['env']['KUBECONFIG'], '/etc/rancher/k3s/k3s.yaml')
                self.assertEqual(kwargs['env']['HELM_DRIVER'], 'secret')
                self.assertTrue(kwargs['capture_output'])
                response = self.k.helm(*args, obj=obj)
                if args[0] == 'history' and response is None:
                    raise subprocess.CalledProcessError(1, argv, output='', stderr='Error: release: not found\n')
            else:
                response = self.k(*args, obj=obj)
                self.assertEqual(response is None, kwargs['stdout'] is None)
            return SimpleNamespace(stdout=json.dumps(response))

        def cli(phase, bundle=None):
            stream = io.StringIO('' if bundle is None else json.dumps(bundle))
            with patch.object(sys, 'argv', [PROGRAM, phase, BUDGET, *command]), patch.object(sys, 'stdin', stream):
                runpy.run_path(PROGRAM, run_name='__main__')

        settings = json.dumps({'control_cpu_targets': {name: 60 for name in LIMITS}})
        with patch('subprocess.run', run), patch.dict(os.environ, HYDRA_CONTROL=settings):
            with patch.dict(os.environ, HELM_KUBEAPISERVER='other'), self.assertRaisesRegex(SystemExit, 'override'):
                cli('apply', self.evals)
            cli('unstarted')
            for name, status, phase, bundle in [
                ('hydra-network', 'deleted', 'unstarted', self.evals),
                ('hydra-network', 'deleted', 'preflight', self.evals),
                ('other', 'unknown', 'unstarted', None),
            ]:
                with patch.dict(self.k.history, {name: [{'revision': 1, 'status': status}]}):
                    self.assertRaisesRegex(SystemExit, 'Unexpected Helm history', cli, phase, bundle)
            cli('preflight', self.evals)
            self.assertFalse(self.k.events)
            cli('apply', self.evals)
            self.assertRaisesRegex(SystemExit, 'no Helm releases', cli, 'unstarted')
            cli('apply', self.evals)
            command = ['k3s', 'kubectl', '-n', 'hydra-fleet']
            helm = ['helm', '-n', 'hydra-fleet']
            with patch.dict(os.environ, KUBECONFIG=''), self.assertRaisesRegex(SystemExit, 'K3s kubeconfig'):
                cli('apply', self.evals)
            with patch.dict(os.environ, KUBECONFIG='/etc/rancher/k3s/k3s.yaml'):
                cli('apply', services('gateway'))
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('seed', 'eval-b'),
                                         ('seed', 'gateway'), ('hpa', 'gateway')])

    def test_staging_rejects_incomplete_or_conflicting_history(self):
        self.k.releases['hydra-network'] = {'version': 1, 'info': {'status': 'pending-install'}}
        self.assertRaisesRegex(ValueError, 'incomplete Helm', self.install, self.evals, preflight=True)
        self.k.releases.clear()
        bundle = services('gateway')
        self.install(bundle)
        self.install(bundle)
        self.k.events.clear()
        rows = self.k.history['hydra-gateway']
        for bad in ('pending-upgrade', 'deployed', 'unknown', 'failed', 'uninstalled', 'deleted'):
            with self.subTest(bad=bad), patch.dict(rows[0], status=bad):
                self.assertRaisesRegex(ValueError, 'history', self.install, bundle)
                self.assertRaisesRegex(ValueError, 'history', self.install, self.evals, preflight=True)
        for bad in (rows[1:], [rows[0], *rows], rows[::-1], []):
            with patch.dict(self.k.history, {'hydra-gateway': bad}), self.assertRaisesRegex(ValueError, 'history'):
                self.install(bundle)
        self.assertFalse(self.k.events)

        def competing(*args, obj=None):
            result = self.k.helm(*args, obj=obj)
            if obj:
                rows[-2]['status'] = 'deployed'
            return result

        self.assertRaisesRegex(ValueError, 'history', self.install, bundle, helm=competing)
        self.assertEqual(self.k.events, [('upgrade', 'gateway')])

    def test_elastic_reinstall_preserves_requested_scale_and_listener(self):
        # Production-profile overlay idea: Rio Build 59e832144, not a code port.
        limits = LIMITS | {'eval-a': 3, 'eval-b': 3}
        bundle = services('eval-a', 'eval-b', limits=limits)
        self.install(bundle, limits)
        self.k.deps['eval-a']['spec']['replicas'] = 3
        self.install(bundle, limits)
        self.assertEqual(self.k.deps['eval-a']['spec']['replicas'], 3)
        self.k.events.clear()
        bundle['items'][0]['spec']['template']['spec']['containers'][0]['image'] = 'changed'
        self.assertRaisesRegex(ValueError, 'fenced evaluator', self.install, bundle, limits, preflight=True)
        self.assertFalse(self.k.events)

    def test_lost_hpa_reuses_release_and_never_reseeds(self):
        bundle = services('gateway')
        self.install(bundle)
        self.k.deps['gateway']['spec']['replicas'] = 3
        del self.k.hpas['gateway']
        self.k.events.clear()
        with patch.dict(self.k.deps, clear=True), self.assertRaisesRegex(ValueError, 'incomplete Helm'):
            self.install(bundle)
        self.assertFalse(self.k.events)
        self.install(bundle)
        self.assertEqual(self.k.events, [('upgrade', 'gateway'), ('rollout', 'deployment/gateway'),
                                         ('upgrade', 'gateway-scale'), ('active', 'hpa/gateway'),
                                         ('rollout', 'deployment/gateway')])
        self.assertEqual(self.k.deps['gateway']['spec']['replicas'], 3)
        self.assertEqual(self.k.writes.count(('seed', 'gateway')), 1)

    def test_existing_release_never_authorizes_reseeding_listener(self):
        self.install(self.evals)
        self.k.events.clear()
        del self.k.deps['eval-a']
        for preflight in (True, False):
            with self.assertRaisesRegex(ValueError, 'Missing deployment membership'):
                self.install(self.evals, preflight=preflight)
        self.assertFalse(self.k.events)

    def test_lost_scaler_requires_original_worker_bindings(self):
        pins = {'worker-a': 'uid-a', 'worker-b': 'uid-b'}
        config = {'workers': [{'name': name, 'uid': uid, 'claimant': name} for name, uid in pins.items()],
                  'intervalMs': 1000, 'scope': 'scope'}
        for limits in ({}, LIMITS):
            self.k = Cluster()
            for name, identity in pins.items():
                worker = self.k.deps[name] = resource(name, 'Deployment')
                worker['metadata'].update(uid=identity, labels={'hydra.io/autoscale': 'true', 'hydra.io/claimant': name})
            bundle = services('scaler', limits=limits)
            dep, cm, _ = bundle['items']
            ref = {'name': cm['metadata']['name']}
            volumes = [{'name': 'scaler', 'projected': {'sources': [{'configMap': ref}]}}]
            dep['spec']['template']['spec']['volumes'] = volumes
            cm['data'] = {'scaler.json': json.dumps(config)}
            self.install(bundle, limits)
            self.install(bundle, limits)  # original UID now in the release
            del self.k.deps['scaler']
            self.k.events.clear()
            ref['name'] = cm['metadata']['name'] = 'scaler-0123456789'
            with (patch.dict(os.environ, HYDRA_RECORD='/state/fleet-receipts.json'),
                  patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'is_symlink', return_value=False),
                  patch.object(Path, 'read_text', return_value=json.dumps(pins)) as checkpoint):
                for override in ({'scope': 'other'}, {'workers': config['workers'][1:]},
                                 {'workers': [w | {'uid': 'other'} for w in config['workers']]}):
                    cm['data'] = {'scaler.json': json.dumps(config | override)}
                    self.assertRaisesRegex(ValueError, 'worker pins', self.install, bundle, limits)
                cm['data'] = {'scaler.json': json.dumps(config | {'intervalMs': 2000})}
                checkpoint.return_value = '{}'
                self.assertRaisesRegex(ValueError, 'worker pins', self.install, bundle, limits)
                checkpoint.return_value = json.dumps(pins)
                with patch.dict(self.k.deps['worker-a']['metadata'], uid='replaced'), self.assertRaises(ValueError):
                    self.install(bundle, limits)
                self.assertFalse(self.k.events)
                self.install(bundle, limits)
            self.assertEqual(self.k.events, [('upgrade', 'scaler'), ('rollout', 'deployment/scaler')])
            self.assertEqual(self.k.releases['hydra-scaler']['version'], 3)

    def test_serial_releases_and_ownership_split(self):
        bundle = services('highs', 'staging-cache')
        bundle['items'] += [{'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': 'hydra-fleet'}},
                            resource('highs', 'Service'), resource('highs', 'NetworkPolicy')]
        self.install(bundle)
        self.assertEqual(self.k.events, [
            ('install', 'network'), ('install', 'highs'), ('seed', 'highs'), ('rollout', 'deployment/highs'),
            ('install', 'highs-scale'), ('active', 'hpa/highs'), ('rollout', 'deployment/highs'),
            ('install', 'staging-cache'), ('rollout', 'deployment/staging-cache')])
        for name, kinds in [('network', ['Service', 'NetworkPolicy']), ('highs', ['PodDisruptionBudget']),
                            ('highs-scale', ['HorizontalPodAutoscaler']),
                            ('staging-cache', ['Deployment', 'PodDisruptionBudget'])]:
            config = self.k.releases['hydra-' + name]['config']
            self.assertEqual([o['kind'] for o in config['resources']], kinds)

    def test_no_foreign_values(self):
        for kind in ('Pod', 'Secret', 'Deployment', 'ConfigMap', 'Namespace'):
            bundle = services('gateway')
            bundle['items'].append(resource('worker-a', kind))
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.install(bundle)
        self.assertFalse(self.k.events)

    def test_unconfirmed_helm_cannot_seed_or_advance(self):
        for state in ('pending-install', 'failed', 'uninstalled', 'superseded'):
            self.k = Cluster(release_state=state)
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, 'Unconfirmed Helm'):
                self.install(self.evals)
            self.assertRaisesRegex(ValueError, 'incomplete Helm', self.install, self.evals)
            self.assertEqual(self.k.events, [('install', 'eval-a')])
            self.assertFalse(self.k.writes)

    def test_independent_status_must_match_the_write(self):
        for field, bad in [('name', 'other'), ('manifest', ''), ('version', 2), ('info', {'status': 'failed'})]:
            self.k = Cluster(status_override={field: bad})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'Unconfirmed Helm'):
                self.install(self.evals)
            self.assertNotEqual(self.k.releases['hydra-eval-a'][field], bad)
            self.assertEqual(self.k.events, [('install', 'eval-a')])
            self.assertFalse(self.k.writes)

    def test_lost_release_owner_or_revision_stops_before_update(self):
        bundle = services('gateway', limits={})
        self.install(bundle, {})
        self.k.events.clear()
        self.k.writes.clear()
        dep = self.k.deps['gateway']
        status = self.k.releases['hydra-gateway']
        for record, key, bad in [
            (dep['metadata'], 'uid', ''), (dep['spec'], 'paused', True),
            (dep['metadata']['annotations'], 'meta.helm.sh/release-name', 'other'),
            (dep['metadata']['annotations'], 'meta.helm.sh/release-namespace', 'other'),
            (dep['metadata']['labels'], 'app.kubernetes.io/managed-by', 'other'),
            (status, 'version', 0), (status, 'namespace', 'other'), (status, 'manifest', ''),
            (status, 'apply_method', 'csa'),
            (status['config'], 'externalScale', True),
        ]:
            with self.subTest(key=key), patch.dict(record, {key: bad}), self.assertRaises(ValueError):
                self.install(bundle, {})
        with patch.dict(self.k.releases, clear=True), self.assertRaisesRegex(ValueError, 'Missing Helm'):
            self.install(bundle, {})
        with patch.dict(self.k.deps, clear=True), self.assertRaisesRegex(ValueError, 'membership'):
            self.install(bundle, {})
        self.assertFalse(self.k.events)
        self.assertFalse(self.k.writes)

    def test_no_recreation_during_upgrade(self):
        bundle = services('gateway', limits={})
        self.install(bundle, {})

        def replaced(*args, obj=None):
            result = self.k.helm(*args, obj=obj)
            if args[0] == 'upgrade':
                self.k.objects['PodDisruptionBudget', 'gateway']['metadata']['uid'] = 'replacement'
            return result

        self.assertRaisesRegex(ValueError, 'Unexpected replacement', self.install, bundle, {}, helm=replaced)
        self.assertEqual(self.k.rollouts, ['deployment/gateway'])

    def test_keep_superseded_config_and_reject_unsafe_reuse(self):
        bundle = services('gateway', limits={})
        self.install(bundle, {})
        old = self.k.objects['ConfigMap', 'gateway-1234567890']
        new = deepcopy(bundle)
        new['items'][1]['metadata']['name'] = 'gateway-0123456789'
        self.k.events.clear()
        for record, key, bad in [(old, 'immutable', False), (old, 'data', {'config': 'drift'}),
                                 (old['metadata']['annotations'], 'helm.sh/resource-policy', '')]:
            with self.subTest(key=key), patch.dict(record, {key: bad}), self.assertRaisesRegex(ValueError, 'contents'):
                self.install(new, {})
        self.assertFalse(self.k.events)
        self.install(new, {})
        self.assertIn(('ConfigMap', 'gateway-1234567890'), self.k.objects)
        with patch.dict(old, immutable=False), self.assertRaisesRegex(ValueError, 'contents'):
            self.install(bundle, {})
        self.install(bundle, {})
        self.assertEqual(self.k.releases['hydra-gateway']['version'], 3)

    def test_rollout_is_not_identity_or_template_evidence(self):
        changes = [('metadata', 'uid', 'replacement'), ('spec', 'paused', True), ('spec', 'template', {})]
        for change in changes:
            def drift(*args, change=change, **kwargs):
                if args[0] == 'rollout':
                    section, key, bad = change
                    self.k.deps['gateway'][section][key] = bad
                return self.k(*args, **kwargs)

            self.k = Cluster()
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.install(services('gateway', 'highs'), kube=drift)
            self.assertFalse(self.k.hpas)
            self.assertNotIn('highs', self.k.deps)

    def test_interrupted_seed_retry_and_target_upgrade(self):
        for name in LIMITS:
            bundle = services(name)
            self.k.pause = True
            self.assertRaises(InterruptedError, self.install, bundle)
            self.assertEqual(self.k.writes[-1], ('seed', name))
            self.k.pause = False
            self.install(bundle)
            live = self.k.deps[name]
            live['spec']['replicas'] = LIMITS[name]
            bundle['items'][0]['spec']['template']['spec']['containers'][0]['image'] = 'new'
            bundle['items'][1]['spec']['metrics'][0]['target'] = 75
            self.install(bundle)
            self.assertEqual(live['spec']['replicas'], LIMITS[name])
            self.assertEqual(live['spec']['template']['spec']['containers'][0]['image'], 'new')
            self.assertEqual(self.k.hpas[name]['spec']['metrics'], [{'target': 75}])
            self.assertEqual(self.k.writes.count(('seed', name)), 1)

    def test_partial_or_ambiguous_inventory_cannot_authorize_creation(self):
        for kind in ('deployments', 'hpa', 'replicasets,pods'):
            def partial(*args, kind=kind, **kwargs):
                if args[:2] == ('get', kind):
                    return {'metadata': {'continue': 'next-page'}, 'items': []}
                return self.k(*args, **kwargs)

            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, 'Incomplete'):
                self.install(self.evals, kube=partial)
        for duplicate in services('gateway')['items']:
            bundle = services('gateway')
            bundle['items'].append(duplicate)
            self.assertRaisesRegex(ValueError, 'Ambiguous', self.install, bundle)
        self.assertFalse(self.k.writes)

    def test_duplicate_live_scaling_objects_never_seed_listeners(self):
        self.install(services('gateway'))
        self.k.writes.clear()
        for objects in (self.k.deps, self.k.hpas):
            with patch.dict(objects, duplicate=objects['gateway']), self.assertRaisesRegex(ValueError, 'Ambiguous'):
                self.install(self.evals)
            self.assertFalse(self.k.writes)

    def test_orphaned_replicaset(self):
        self.k.orphans = [{'kind': 'ReplicaSet'}]
        self.assertRaisesRegex(ValueError, 'orphaned resources', self.install, self.evals)
        self.assertFalse(self.k.writes)

    def test_listener_replay_never_rolls_or_resizes(self):
        self.install(self.evals, preflight=True)
        self.assertFalse(self.k.writes)
        self.install(self.evals)
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('seed', 'eval-b')])
        self.k.writes.clear()
        self.install(self.evals)
        for count in (1, 3):
            self.k.deps['eval-a']['spec']['replicas'] = count
            self.assertRaisesRegex(ValueError, 'ownership or scale', self.install, self.evals, preflight=True)
        self.k.deps['eval-a']['spec']['replicas'] = 2
        self.evals['items'][1]['spec']['template']['spec']['containers'][0]['image'] = 'new'
        for preflight in (True, False):
            self.assertRaisesRegex(ValueError, 'fenced evaluator', self.install, self.evals, preflight=preflight)
        self.assertFalse(self.k.writes)

    def test_conflicting_autoscalers_and_foreign_ownership(self):
        bundle = services('gateway', 'scaler', 'staging-cache')
        self.install(bundle)
        self.assertEqual(list(self.k.hpas), ['gateway'])
        self.k.writes.clear()
        hpa = self.k.hpas['gateway']
        for target in ('eval-a', 'worker-b', 'coordinator', 'scaler'):
            hpa['spec']['scaleTargetRef']['name'] = target
            self.assertRaisesRegex(ValueError, 'Unexpected autoscaler', self.install, self.evals, preflight=True)
        hpa['spec']['scaleTargetRef']['name'] = 'gateway'
        self.assertRaisesRegex(ValueError, 'Unexpected autoscaler', self.install, self.evals, {}, preflight=True)
        self.k.hpas.clear()
        self.assertRaisesRegex(ValueError, 'Cannot revert', self.install, self.evals, {}, preflight=True)
        self.k.deps['gateway']['metadata']['labels'].clear()
        self.assertRaisesRegex(ValueError, 'ownership or scale', self.install, self.evals, preflight=True)
        self.assertFalse(self.k.writes)

    def test_external_staging_preflight(self):
        verify = control['external_staging']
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
            self.assertRaisesRegex(ValueError, 'Nix public key', verify, good, invalid)

    def test_listener_growth_does_not_reset_scale_or_allow_eviction(self):
        limits = LIMITS | capacity['listenerMax']
        bundle = services('eval-a', 'eval-b', limits=limits)
        self.install(bundle, limits, preflight=True)
        self.install(bundle, limits)
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('hpa', 'eval-a'),
                                         ('seed', 'eval-b'), ('hpa', 'eval-b')])
        self.k.deps['eval-a']['spec']['replicas'] = 3
        self.k.writes.clear()
        self.install(bundle, limits)
        self.assertEqual(self.k.writes, [('hpa', 'eval-a'), ('hpa', 'eval-b')])
        self.assertEqual(self.k.deps['eval-a']['spec']['replicas'], 3)
        self.k.writes.clear()
        for bad in ('Max', 'Min', None):
            for obj in (self.k.hpas['eval-a'], bundle['items'][1]):
                with (patch.dict(obj['spec'], behavior={'scaleDown': {'selectPolicy': bad}}),
                      self.assertRaisesRegex(ValueError, 'Unsafe evaluator scale-down')):
                    self.install(bundle, limits)
        self.assertRaisesRegex(ValueError, 'Unexpected autoscaler', self.install, self.evals, preflight=True)
        self.assertRaisesRegex(ValueError, 'external staging', self.install, services('staging-cache'), limits)
        with patch.dict(self.k.deps, {'staging-cache': resource('staging-cache', 'Deployment')}):
            self.assertRaisesRegex(ValueError, 'external staging', self.install, bundle, limits, preflight=True)
        self.assertFalse(self.k.writes)

    def test_scaling_active_does_not_prove_rollout(self):
        def scaling(*args, obj=None):
            if args[0] == 'wait':
                self.k.deps['gateway']['spec']['replicas'] = 3
            if args[0] == 'rollout' and self.k.deps['gateway']['spec']['replicas'] == 3:
                raise TimeoutError('only two available')
            return self.k(*args, obj=obj)

        with self.assertRaisesRegex(TimeoutError, 'only two available'):
            self.install(services('gateway', 'highs'), kube=scaling)
        self.assertNotIn('highs', self.k.deps)

    def test_static_control(self):
        fixed = services('eval-a', 'eval-b', limits={})
        self.install(fixed, {}, preflight=True)
        self.assertFalse(self.k.writes)
        self.install(fixed, {})
        self.assertEqual(self.k.rollouts, ['deployment/eval-a', 'deployment/eval-b'])
        self.k.writes.clear()
        self.install(fixed, {})
        self.k.deps['eval-b']['spec']['template']['spec']['containers'][0]['image'] = 'changed'
        for preflight in (True, False):
            self.assertRaisesRegex(ValueError, 'fenced evaluator', self.install, fixed, {}, preflight=preflight)
        self.assertFalse(self.k.writes)
        self.install(services('gateway', 'scaler', limits={}), {})
        self.assertEqual(self.k.rollouts[-2:], ['deployment/gateway', 'deployment/scaler'])
        self.k.deps['gateway']['spec']['replicas'] = 1
        self.install(services('gateway', limits={}), {})
        self.assertEqual(self.k.deps['gateway']['spec']['replicas'], 2)
        self.assertEqual(self.k.writes[-2:], [('repair', 'gateway'), ('fixed', 'gateway')])
        self.k.deps['eval-a']['spec']['replicas'] = 0
        self.assertRaisesRegex(ValueError, 'ownership or scale', self.install, fixed, {}, preflight=True)


class Verification(unittest.TestCase):
    def fleet(self, limits=LIMITS, upgrade=False):
        self.k = Cluster()
        self.pins = {'worker-b': 'uid-b', 'worker-a': 'uid-a'}  # placement order, not lexical order
        placements = [{'id': n, 'claimant': n[-1]} for n in self.pins]
        queue = {'wireHistory': 'wire', 'scope': 'scope', 'destination': {'ledgerHistory': 'ledger'},
                 'rule': {'placements': placements}}
        self.saved = {'version': 2, 'receipt_a': {'managedWarmQueue': queue}}
        self.settings = {'control_cpu_targets': limits or None, 'listener_cpu_targets':
                         capacity['listenerMax'] if 'eval-a' in limits else None}
        bundle = services('eval-a', 'eval-b', 'scaler', 'coordinator', 'gateway', 'highs', limits=limits)
        self.bundle = bundle
        worker_items = []
        workers = []
        for name, identity in self.pins.items():
            warm = name == 'worker-b'
            workers.append({'name': name, 'uid': identity, 'claimant': name[-1], 'baseline': warm})
            labels = {'hydra.io/autoscale': 'true', 'hydra.io/claimant': name[-1], 'hydra.io/worker': name}
            dep = resource(name, 'Deployment', selector={'matchLabels': labels}, strategy={'type': 'Recreate'},
                           replicas=int(warm), template={'metadata': {'labels': labels.copy()}, 'spec': {}})
            notes = {'hydra.io/history': 'wire', 'hydra.io/scope': 'scope'}
            dep['metadata'].update(labels=labels.copy(), annotations=notes)
            cm = resource(name + '-1234567890', 'ConfigMap')
            cm['metadata'].pop('labels')
            cm.update(immutable=True, data={'worker.json': name})
            worker_items.extend([cm, dep])
        self.scaler = {'history': 'ledger', 'wireHistory': 'wire', 'scope': 'scope', 'workers': workers}
        for obj in bundle['items'] + worker_items:
            name = obj['metadata']['name']
            if obj['kind'] == 'ConfigMap':
                if name.startswith('scaler-'):
                    obj['data'] = {'scaler.json': json.dumps(self.scaler)}
                if name.startswith('eval-'):
                    obj['data'] = {'evaluator.json': 'journal_' + name[5]}
            if obj['kind'] != 'Deployment':
                continue
            worker = name in self.pins
            if not worker:
                obj['spec']['template']['metadata'] = {'labels': {'app': name}}
            cm = {'name': name + '-1234567890'}
            volume = {'name': 'worker' if worker else 'config', 'configMap': cm}
            if name == 'scaler':
                volume = {'name': name, 'projected': {'sources': [{'configMap': cm}]}}
            pod = obj['spec']['template']['spec']
            pod['volumes'] = [volume, {'name': 'postgres', 'secret': {'secretName': 'postgres-' + name}}]
            pod['containers'] = [{'name': 'worker' if worker else name, 'image': 'builder' if worker else 'control'}]
            if name == 'gateway':
                pod['containers'].append({'name': 'proxy', 'image': 'control'})
            pod['initContainers'] = [{'name': 'object-cache' if worker else 'prepare', 'image': 'control'}]
        for obj in bundle['items'] + worker_items:
            name = obj['metadata']['name']
            if obj['kind'] == 'Deployment' and name not in ('scaler', 'coordinator'):
                bundle['items'].append(resource(name, 'Service', selector=obj['spec']['selector']['matchLabels'],
                                                ports=[{'port': 20060}]))
        for _ in range(2 if upgrade else 1):
            control['install'](self.k, bundle, limits, False, self.k.helm)
        bundle['items'].extend(worker_items)
        for item in deepcopy(worker_items):
            kind, meta = item['kind'], item['metadata']
            name = meta['name']
            if kind == 'Deployment':
                self.k.deps[name] = item
                meta['uid'] = self.pins[name]
                meta['labels'].update({'hydra.io/activation': 'active-2', 'hydra.io/scale-revision': 'active-3'})
                item['spec']['template']['metadata']['labels']['hydra.io/activation'] = 'active-2'
                item['spec']['template']['defaulted'] = True
            else:
                self.k.objects[kind, name] = item
                meta['uid'] = 'uid-' + name
        for name, dep in self.k.deps.items():
            dep['metadata']['generation'] = 4
            if name in limits:
                dep['spec']['replicas'] = limits[name]
            count = dep['spec']['replicas']
            dep['status'] = {'observedGeneration': 4}
            if count:
                dep['status'].update(replicas=count, readyReplicas=count,
                                     updatedReplicas=count, availableReplicas=count)

    def verify(self):
        def read(argv, **kwargs):
            self.assertIsNone(kwargs['input'])
            args = argv[5:]
            if argv[0] == 'helm':
                self.assertIn(args[0], ('get', 'list', 'history', 'status'))
                result = self.k.helm(*args)
            else:
                self.assertTrue(args[0] == 'get' or (args[0] == 'patch' and '--dry-run=server' in args))
                result = self.k(*args)
            return SimpleNamespace(stdout=json.dumps(result))

        files = {Path(BUDGET): capacity, Path('/state/receipt'): self.saved,
                 Path('/state/worker-deployments.json'): self.pins}
        command = [PROGRAM, 'verify', BUDGET, 'kubectl', '--context', 'example', '-n', 'hydra-fleet']
        with (patch.object(sys, 'argv', command), patch.object(sys, 'stdin', io.StringIO(json.dumps(self.bundle))),
              patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'is_symlink', return_value=False),
              patch.object(Path, 'read_text', lambda p: json.dumps(files[p])), patch('subprocess.run', read),
              patch.dict(os.environ, HYDRA_RECORD='/state/receipt', HYDRA_CONTROL=json.dumps(self.settings))):
            control['main']()

    def setUp(self):
        self.enterContext(patch.dict(os.environ, HYDRA_GROUPED_CHART='/chart'))
        self.fleet()

    def test_fixed_elastic_and_listener_growth_at_idle(self):
        self.verify()
        for limits in ({}, LIMITS | capacity['listenerMax']):
            self.fleet(limits, upgrade=True)
            self.verify()

    def test_unactivated_and_stale_markers(self):
        worker = self.k.deps['worker-a']
        labels = worker['metadata']['labels']
        template = worker['spec']['template']['metadata']['labels']
        labels.pop('hydra.io/scale-revision')
        labels.pop('hydra.io/activation')
        template.pop('hydra.io/activation')
        self.verify()
        labels['hydra.io/scale-revision'] = 'active-3'
        for marker in ('active-0', 'active-04', 'active-4', 'active-5'):
            labels['hydra.io/activation'] = template['hydra.io/activation'] = marker
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, 'activation labels'):
                self.verify()

    def test_no_repair_or_adoption(self):
        for inventory, key in [(self.k.deps, name) for name in self.k.deps] + [
                (self.k.hpas, 'gateway'), (self.k.releases, 'hydra-scaler'),
                (self.k.objects, ('ConfigMap', 'worker-a-1234567890'))]:
            with self.subTest(key=key), patch.dict(inventory), self.assertRaises(ValueError):
                del inventory[key]
                self.verify()
        with (patch.dict(self.k.deps, duplicate=self.k.deps['worker-a']),
              self.assertRaisesRegex(ValueError, 'Ambiguous')):
            self.verify()
        with (patch.dict(self.k.history['hydra-coordinator'][0], status='failed'),
              self.assertRaisesRegex(ValueError, 'history')):
            self.verify()

    def test_routing_and_mounted_identity(self):
        spec = self.k.objects['Service', 'eval-a']['spec']
        for changed in ({'selector': {'app': 'eval-b'}}, {'ports': [{'port': 20061}]}):
            with patch.dict(spec, changed), self.assertRaisesRegex(ValueError, 'service routing'):
                self.verify()
        for name in ('eval-a', 'coordinator', 'scaler'):
            foreign = deepcopy(self.k.deps[name])
            foreign['metadata']['name'] = 'other'
            with patch.dict(self.k.deps, other=foreign), self.assertRaisesRegex(ValueError, 'Ambiguous Deployment'):
                self.verify()
        with patch.dict(self.k.hpas['gateway']['spec'], metrics=[]), self.assertRaisesRegex(ValueError, 'metrics'):
            self.verify()
        # Even a mutating admission webhook that rewrites our dry run must
        # not be allowed to redirect B to A's journal or application login.
        deps = self.k.deps
        with patch.dict(deps['eval-b']['spec']['template']['spec'], volumes=deps['eval-a']['spec']['template']['spec']['volumes']), \
                patch.dict(control['verify'].__globals__, check_template=lambda *_: None):
            self.assertRaisesRegex(ValueError, 'mounts', self.verify)

    def test_roles_images_activation_and_status(self):
        deps = self.k.deps
        pods = {name: dep['spec']['template']['spec'] for name, dep in deps.items()}
        for obj, key, value in [
            (self.saved, 'version', 1), (self.pins, 'worker-b', 'other'),
            (deps['worker-a']['metadata'], 'uid', 'other'), (deps['worker-b']['spec'], 'paused', True),
            (deps['worker-a']['metadata']['labels'], 'hydra.io/activation', 'active-4'),
            (deps['worker-a']['metadata']['labels'], 'hydra.io/scale-revision', 'cold'),
            (deps['worker-b']['metadata']['annotations'], 'hydra.io/history', 'other'),
            (pods['worker-a']['containers'][0], 'image', 'control'),
            (pods['worker-b']['containers'][0], 'command', ['wrong-entrypoint']),
            (pods['worker-b']['initContainers'][0], 'image', 'builder'),
            (pods['gateway']['containers'][1], 'image', 'builder'),
            (pods['scaler']['containers'][0], 'name', 'scheduler'),
            (pods['coordinator']['initContainers'][0], 'image', 'builder'),
            (pods['eval-b']['volumes'][1]['secret'], 'secretName', 'postgres-eval-a'),
            (pods['eval-a']['volumes'][0]['configMap'], 'name', 'eval-b-1234567890'),
            (pods['eval-b']['containers'][0], 'image', 'builder'),
            (deps['eval-a']['spec'], 'paused', True), (deps['scaler']['status'], 'updatedReplicas', 1),
            (deps['gateway']['status'], 'observedGeneration', 3), (deps['gateway']['status'], 'replicas', 4),
        ]:
            with self.subTest(key=key, value=value), patch.dict(obj, {key: value}), self.assertRaises(ValueError):
                self.verify()

    def test_scaler_order_bound_to_receipt_not_live_agreement(self):
        queue = self.saved['receipt_a']['managedWarmQueue']
        queue['rule']['placements'].reverse()
        self.assertRaisesRegex(ValueError, 'original worker bindings', self.verify)

    def test_fixed_upgrade_uid_must_match_the_recorded_manifest(self):
        self.fleet({}, upgrade=True)
        status = self.k.releases['hydra-scaler']
        for obj in status['config']['resources']:
            if obj['kind'] == 'Deployment':
                obj['metadata']['uid'] = 'replaced'
        status['manifest'] = status['manifest'].replace('uid-scaler', 'replaced')
        self.assertRaisesRegex(ValueError, 'recorded manifest', self.verify)

    def test_immutable_configuration_including_ordered_scaler(self):
        cm = self.k.objects['ConfigMap', 'scaler-1234567890']
        for key in ('scope', 'wireHistory', 'history', 'workers'):
            changed = self.scaler | {key: self.scaler['workers'][::-1] if key == 'workers' else 'wrong'}
            with (patch.dict(cm['data'], {'scaler.json': json.dumps(changed)}),
                  self.assertRaisesRegex(ValueError, 'ConfigMap')):
                self.verify()
        for name in ('eval-a', 'eval-b', 'worker-a', 'scaler', 'gateway', 'coordinator'):
            obj = self.k.objects['ConfigMap', name + '-1234567890']
            for change in ({'data': {'evaluator.json': 'journal_other'}}, {'immutable': False},
                           {'binaryData': {'k': 'MQ=='}}):
                with self.subTest(name=name, change=change), patch.dict(obj, **change), self.assertRaises(ValueError):
                    self.verify()


if __name__ == '__main__':
    unittest.main()
