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
install = runpy.run_path(PROGRAM)['install']
LIMITS = json.loads(Path(BUDGET).read_text())['maxReplicas']
del sys.argv[1:]


def resource(name, kind, **spec):
    meta = {'name': name, 'namespace': 'hydra-fleet', 'labels': {'hydra.io/control-scaling': 'cpu-v1'}}
    return {'apiVersion': 'v1', 'kind': kind, 'metadata': meta, 'spec': spec}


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
    for name in names:
        if name not in ('highs', 'staging-cache'):
            items.append({'apiVersion': 'v1', 'kind': 'ConfigMap',
                          'metadata': {'name': name + '-1234567890', 'namespace': 'hydra-fleet'},
                          'immutable': True, 'data': {'config': 'public'}})
        if limits or not name.startswith('eval-'):
            items.append(resource(name, 'PodDisruptionBudget'))
    return {'kind': 'List', 'items': items}


class Cluster:
    def __init__(self):
        self.deps, self.hpas = {}, {}
        self.orphans = []
        self.writes = []
        self.rollouts = []
        self.pause = False
        self.objects = {}
        self.releases = {}
        self.events = []
        self.history = {}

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
            return deepcopy(self.releases[args[1]])
        verb, release, chart, *flags = args
        assert chart == '/chart' and release == 'hydra-' + obj['component']
        assert verb == ('upgrade' if release in self.releases else 'install')
        if verb == 'upgrade':
            assert flags.pop(0) == '--reset-values'
        assert flags == ['--server-side=true', '--no-hooks', '--wait=hookOnly', '--timeout=600s', '--values', '-']
        self.events.append((verb, obj['component']))
        manifest = ''
        for obj_in in obj['resources']:
            item = deepcopy(obj_in)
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
        self.releases[release] = {'name': release, 'namespace': ns, 'version': revision, 'info': {'status': 'deployed'},
                                  'config': deepcopy(obj), 'manifest': manifest, 'apply_method': 'ssa'}

    def __call__(self, *args, obj=None):
        if args == ('get', 'secrets', '--field-selector=type=helm.sh/release.v1', '-o', 'json'):
            return {'items': [{'metadata': {'name': name}} for name in self.history]}
        if args == ('get', 'deployments', '-o', 'json'):
            return {'items': deepcopy(list(self.deps.values()))}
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
        chart = patch.dict(os.environ, HYDRA_GROUPED_CHART='/chart')
        chart.start()
        self.addCleanup(chart.stop)
        self.k = Cluster()
        self.evals = services('eval-a', 'eval-b')

    def install(self, bundle, limits, preflight, kube=None):
        install(kube or self.k, bundle, limits, preflight, self.k.helm)

    def test_cli_namespace_and_serialization(self):
        command = ['kubectl', '--context', 'example', '-n', 'hydra-fleet']
        helm = ['helm', '--kube-context', 'example', '-n', 'hydra-fleet']

        def run(argv, **kwargs):
            self.assertTrue(kwargs['check'])
            obj = json.loads(kwargs['input']) if kwargs['input'] else None
            if argv[0] == 'helm':
                self.assertEqual(argv[:len(helm)], helm)
                if command[0] == 'k3s':
                    self.assertEqual(kwargs['env']['KUBECONFIG'], '/etc/rancher/k3s/k3s.yaml')
                self.assertEqual(kwargs['env']['HELM_DRIVER'], 'secret')
                self.assertTrue(kwargs['capture_output'])
                response = self.k.helm(*argv[len(helm):], obj=obj)
                if argv[len(helm)] == 'history' and response is None:
                    raise subprocess.CalledProcessError(1, argv, output='', stderr='Error: release: not found\n')
                return SimpleNamespace(stdout=json.dumps(response))
            self.assertEqual(argv[:len(command)], command)
            response = self.k(*argv[len(command):], obj=obj)
            self.assertEqual(response is None, kwargs['stdout'] is None)
            return SimpleNamespace(stdout=json.dumps(response))

        settings = json.dumps({'control_cpu_targets': {name: 60 for name in LIMITS}})
        def cli(phase, bundle):
            stream = io.StringIO('' if bundle is None else json.dumps(bundle))
            with patch.object(sys, 'argv', [PROGRAM, phase, BUDGET, *command]), patch.object(sys, 'stdin', stream):
                runpy.run_path(PROGRAM, run_name='__main__')

        with patch('subprocess.run', run), patch.dict(os.environ, HYDRA_CONTROL=settings):
            with patch.dict(os.environ, HELM_KUBEAPISERVER='other'), self.assertRaisesRegex(SystemExit, 'override'):
                cli('apply', self.evals)
            cli('unstarted', None)
            self.k.history['hydra-network'] = [{'revision': 1, 'status': 'deleted'}]
            for phase in ('unstarted', 'preflight'):
                with self.assertRaisesRegex(SystemExit, 'Unexpected Helm history'):
                    cli(phase, self.evals)
            self.k.history.clear()
            with patch.dict(self.k.history, {'other': [{'revision': 1, 'status': 'unknown'}]}), \
                    self.assertRaisesRegex(SystemExit, 'Unexpected Helm history'):
                cli('unstarted', None)
            cli('preflight', self.evals)
            self.assertFalse(self.k.events)
            cli('apply', self.evals)
            with self.assertRaisesRegex(SystemExit, 'no Helm releases'):
                cli('unstarted', None)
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
        with self.assertRaisesRegex(ValueError, 'incomplete Helm'):
            self.install(self.evals, LIMITS, True)
        self.k.releases.clear()
        bundle = services('gateway')
        self.install(bundle, LIMITS, False)
        self.install(bundle, LIMITS, False)
        self.k.events.clear()
        rows = self.k.history['hydra-gateway']
        for bad in ('pending-upgrade', 'deployed', 'unknown', 'failed', 'uninstalled', 'deleted'):
            with self.subTest(bad=bad), patch.dict(rows[0], status=bad):
                with self.assertRaisesRegex(ValueError, 'history'):
                    self.install(bundle, LIMITS, False)
                with self.assertRaisesRegex(ValueError, 'history'):
                    self.install(self.evals, LIMITS, True)
        for bad in (rows[1:], [rows[0], *rows], rows[::-1], []):
            with patch.dict(self.k.history, {'hydra-gateway': bad}), self.assertRaisesRegex(ValueError, 'history'):
                self.install(bundle, LIMITS, False)
        self.assertFalse(self.k.events)

        def competing(*args, obj=None):
            result = self.k.helm(*args, obj=obj)
            if obj:
                rows[-2]['status'] = 'deployed'
            return result

        with self.assertRaisesRegex(ValueError, 'history'):
            install(self.k, bundle, LIMITS, False, competing)
        self.assertEqual(self.k.events, [('upgrade', 'gateway')])

    def test_elastic_reinstall_preserves_requested_scale_and_listener(self):
        # Production-profile overlay idea: Rio Build 59e832144, not a code port.
        limits = LIMITS | {'eval-a': 3, 'eval-b': 3}
        bundle = services('eval-a', 'eval-b', limits=limits)
        self.install(bundle, limits, False)
        self.k.deps['eval-a']['spec']['replicas'] = 3
        self.install(bundle, limits, False)
        self.assertEqual(self.k.deps['eval-a']['spec']['replicas'], 3)
        self.k.events.clear()
        bundle['items'][0]['spec']['template']['spec']['containers'][0]['image'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'fenced evaluator'):
            self.install(bundle, limits, True)
        self.assertFalse(self.k.events)

    def test_lost_hpa_reuses_release_and_never_reseeds(self):
        bundle = services('gateway')
        self.install(bundle, LIMITS, False)
        self.k.deps['gateway']['spec']['replicas'] = 3
        del self.k.hpas['gateway']
        self.k.events.clear()
        with patch.dict(self.k.deps, clear=True), self.assertRaisesRegex(ValueError, 'incomplete Helm'):
            self.install(bundle, LIMITS, False)
        self.assertFalse(self.k.events)
        self.install(bundle, LIMITS, False)
        self.assertEqual(self.k.events, [('upgrade', 'gateway'), ('rollout', 'deployment/gateway'),
                                         ('upgrade', 'gateway-scale'), ('active', 'hpa/gateway'),
                                         ('rollout', 'deployment/gateway')])
        self.assertEqual(self.k.deps['gateway']['spec']['replicas'], 3)
        self.assertEqual(self.k.writes.count(('seed', 'gateway')), 1)

    def test_existing_release_never_authorizes_reseeding_listener(self):
        self.install(self.evals, LIMITS, False)
        self.k.events.clear()
        del self.k.deps['eval-a']
        for preflight in (True, False):
            with self.assertRaisesRegex(ValueError, 'Missing deployment membership'):
                self.install(self.evals, LIMITS, preflight)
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
            self.install(bundle, limits, False)
            self.install(bundle, limits, False)  # original UID now in the release
            del self.k.deps['scaler']
            self.k.events.clear()
            ref['name'] = cm['metadata']['name'] = 'scaler-0123456789'
            with (patch.dict(os.environ, HYDRA_RECORD='/state/fleet-receipts.json'),
                  patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'is_symlink', return_value=False),
                  patch.object(Path, 'read_text', return_value=json.dumps(pins)) as checkpoint):
                for override in ({'scope': 'other'}, {'workers': config['workers'][1:]},
                                 {'workers': [w | {'uid': 'other'} for w in config['workers']]}):
                    cm['data'] = {'scaler.json': json.dumps(config | override)}
                    with self.assertRaisesRegex(ValueError, 'worker pins'):
                        self.install(bundle, limits, False)
                cm['data'] = {'scaler.json': json.dumps(config | {'intervalMs': 2000})}
                checkpoint.return_value = '{}'
                with self.assertRaisesRegex(ValueError, 'worker pins'):
                    self.install(bundle, limits, False)
                checkpoint.return_value = json.dumps(pins)
                with patch.dict(self.k.deps['worker-a']['metadata'], uid='replaced'), self.assertRaises(ValueError):
                    self.install(bundle, limits, False)
                self.assertFalse(self.k.events)
                self.install(bundle, limits, False)
            self.assertEqual(self.k.events, [('upgrade', 'scaler'), ('rollout', 'deployment/scaler')])
            self.assertEqual(self.k.releases['hydra-scaler']['version'], 3)

    def test_serial_releases_and_ownership_split(self):
        bundle = services('highs', 'staging-cache')
        bundle['items'] += [{'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': 'hydra-fleet'}},
                            resource('highs', 'Service'), resource('highs', 'NetworkPolicy')]
        self.install(bundle, LIMITS, False)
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
                self.install(bundle, LIMITS, False)
        self.assertFalse(self.k.events)

    def test_unconfirmed_helm_cannot_seed_or_advance(self):
        for state in ('pending-install', 'failed', 'uninstalled', 'superseded'):
            def helm(*args, obj=None, state=state):
                result = self.k.helm(*args, obj=obj)
                if obj:
                    self.k.releases[args[1]]['info']['status'] = state
                return result

            self.k = Cluster()
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, 'Unconfirmed Helm'):
                install(self.k, self.evals, LIMITS, False, helm)
            with self.assertRaisesRegex(ValueError, 'incomplete Helm'):
                self.install(self.evals, LIMITS, False)
            self.assertEqual(self.k.events, [('install', 'eval-a')])
            self.assertFalse(self.k.writes)

    def test_independent_status_must_match_the_write(self):
        for field, bad in [('name', 'other'), ('manifest', ''), ('version', 2), ('info', {'status': 'failed'})]:
            def lost(*args, obj=None, field=field, bad=bad):
                result = self.k.helm(*args, obj=obj)
                if args[0] == 'status':
                    result[field] = bad
                return result

            self.k = Cluster()
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'Unconfirmed Helm'):
                install(self.k, self.evals, LIMITS, False, lost)
            self.assertEqual(self.k.events, [('install', 'eval-a')])
            self.assertFalse(self.k.writes)

    def test_lost_release_owner_or_revision_stops_before_update(self):
        bundle = services('gateway', limits={})
        self.install(bundle, {}, False)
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
                self.install(bundle, {}, False)
        with patch.dict(self.k.releases, clear=True), self.assertRaisesRegex(ValueError, 'Missing Helm'):
            self.install(bundle, {}, False)
        with patch.dict(self.k.deps, clear=True), self.assertRaisesRegex(ValueError, 'membership'):
            self.install(bundle, {}, False)
        self.assertFalse(self.k.events)
        self.assertFalse(self.k.writes)

    def test_no_recreation_during_upgrade(self):
        bundle = services('gateway', limits={})
        self.install(bundle, {}, False)

        def replaced(*args, obj=None):
            result = self.k.helm(*args, obj=obj)
            if args[0] == 'upgrade':
                self.k.objects['PodDisruptionBudget', 'gateway']['metadata']['uid'] = 'replacement'
            return result

        with self.assertRaisesRegex(ValueError, 'Unexpected replacement'):
            install(self.k, bundle, {}, False, replaced)
        self.assertEqual(self.k.rollouts, ['deployment/gateway'])

    def test_keep_superseded_config_and_reject_unsafe_reuse(self):
        bundle = services('gateway', limits={})
        self.install(bundle, {}, False)
        old = self.k.objects['ConfigMap', 'gateway-1234567890']
        new = deepcopy(bundle)
        new['items'][1]['metadata']['name'] = 'gateway-0123456789'
        self.k.events.clear()
        for record, key, bad in [(old, 'immutable', False), (old, 'data', {'config': 'drift'}),
                                 (old['metadata']['annotations'], 'helm.sh/resource-policy', '')]:
            with self.subTest(key=key), patch.dict(record, {key: bad}), self.assertRaisesRegex(ValueError, 'contents'):
                self.install(new, {}, False)
        self.assertFalse(self.k.events)
        self.install(new, {}, False)
        self.assertIn(('ConfigMap', 'gateway-1234567890'), self.k.objects)
        with patch.dict(old, immutable=False), self.assertRaisesRegex(ValueError, 'contents'):
            self.install(bundle, {}, False)
        self.install(bundle, {}, False)
        self.assertEqual(self.k.releases['hydra-gateway']['version'], 3)

    def test_rollout_is_not_identity_or_template_evidence(self):
        for change in ('uid', 'paused', 'template'):
            self.k = Cluster()

            def drift(*args, obj=None, change=change):
                if args[0] == 'rollout':
                    dep = self.k.deps['gateway']
                    if change == 'uid':
                        dep['metadata']['uid'] = 'replacement'
                    elif change == 'paused':
                        dep['spec']['paused'] = True
                    else:
                        dep['spec']['template'] = {}
                return self.k(*args, obj=obj)

            with self.subTest(change=change), self.assertRaises(ValueError):
                self.install(services('gateway', 'highs'), LIMITS, False, drift)
            self.assertFalse(self.k.hpas)
            self.assertNotIn('highs', self.k.deps)

    def test_interrupted_seed_retry_and_target_upgrade(self):
        for name in LIMITS:
            bundle = services(name)
            self.k.pause = True
            with self.assertRaises(InterruptedError):
                self.install(bundle, LIMITS, False)
            self.assertEqual(self.k.writes[-1], ('seed', name))
            self.k.pause = False
            self.install(bundle, LIMITS, False)
            live = self.k.deps[name]
            live['spec']['replicas'] = LIMITS[name]
            bundle['items'][0]['spec']['template']['spec']['containers'][0]['image'] = 'new'
            bundle['items'][1]['spec']['metrics'][0]['target'] = 75
            self.install(bundle, LIMITS, False)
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
                self.install(self.evals, LIMITS, False, partial)
        for duplicate in services('gateway')['items']:
            bundle = services('gateway')
            bundle['items'].append(duplicate)
            with self.assertRaisesRegex(ValueError, 'Ambiguous'):
                self.install(bundle, LIMITS, False)
        self.assertFalse(self.k.writes)

    def test_duplicate_live_scaling_objects_never_seed_listeners(self):
        self.install(services('gateway'), LIMITS, False)
        self.k.writes.clear()
        for objects in (self.k.deps, self.k.hpas):
            with patch.dict(objects, duplicate=objects['gateway']), self.assertRaisesRegex(ValueError, 'Ambiguous'):
                self.install(self.evals, LIMITS, False)
            self.assertFalse(self.k.writes)

    def test_orphaned_replicaset(self):
        self.k.orphans = [{'kind': 'ReplicaSet'}]
        with self.assertRaisesRegex(ValueError, 'orphaned resources'):
            self.install(self.evals, LIMITS, False)
        self.assertFalse(self.k.writes)

    def test_listener_replay_never_rolls_or_resizes(self):
        self.install(self.evals, LIMITS, True)
        self.assertFalse(self.k.writes)
        self.install(self.evals, LIMITS, False)
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('seed', 'eval-b')])
        self.k.writes.clear()
        self.install(self.evals, LIMITS, False)
        for count in (1, 3):
            self.k.deps['eval-a']['spec']['replicas'] = count
            with self.assertRaisesRegex(ValueError, 'ownership or scale'):
                self.install(self.evals, LIMITS, True)
        self.k.deps['eval-a']['spec']['replicas'] = 2
        self.evals['items'][1]['spec']['template']['spec']['containers'][0]['image'] = 'new'
        for preflight in (True, False):
            with self.assertRaisesRegex(ValueError, 'fenced evaluator'):
                self.install(self.evals, LIMITS, preflight)
        self.assertFalse(self.k.writes)

    def test_conflicting_autoscalers_and_foreign_ownership(self):
        bundle = services('gateway', 'scaler', 'staging-cache')
        self.install(bundle, LIMITS, False)
        self.assertEqual(list(self.k.hpas), ['gateway'])
        self.k.writes.clear()
        hpa = self.k.hpas['gateway']
        for target in ('eval-a', 'worker-b', 'coordinator', 'scaler'):
            hpa['spec']['scaleTargetRef']['name'] = target
            with self.assertRaisesRegex(ValueError, 'Unexpected autoscaler'):
                self.install(self.evals, LIMITS, True)
        hpa['spec']['scaleTargetRef']['name'] = 'gateway'
        with self.assertRaisesRegex(ValueError, 'Unexpected autoscaler'):
            self.install(self.evals, {}, True)
        self.k.hpas.clear()
        with self.assertRaisesRegex(ValueError, 'Cannot revert'):
            self.install(self.evals, {}, True)
        self.k.deps['gateway']['metadata']['labels'].clear()
        with self.assertRaisesRegex(ValueError, 'ownership or scale'):
            self.install(self.evals, LIMITS, True)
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
        self.install(bundle, limits, True)
        self.install(bundle, limits, False)
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('hpa', 'eval-a'),
                                         ('seed', 'eval-b'), ('hpa', 'eval-b')])
        self.k.deps['eval-a']['spec']['replicas'] = 3
        self.k.writes.clear()
        self.install(bundle, limits, False)
        self.assertEqual(self.k.writes, [('hpa', 'eval-a'), ('hpa', 'eval-b')])
        self.assertEqual(self.k.deps['eval-a']['spec']['replicas'], 3)
        self.k.writes.clear()
        for bad in ('Max', 'Min', None):
            for obj in (self.k.hpas['eval-a'], bundle['items'][1]):
                with (patch.dict(obj['spec'], behavior={'scaleDown': {'selectPolicy': bad}}),
                      self.assertRaisesRegex(ValueError, 'Unsafe evaluator scale-down')):
                    self.install(bundle, limits, False)
        with self.assertRaisesRegex(ValueError, 'Unexpected autoscaler'):
            self.install(self.evals, LIMITS, True)
        with self.assertRaisesRegex(ValueError, 'external staging'):
            self.install(services('staging-cache'), limits, False)
        with patch.dict(self.k.deps, {'staging-cache': resource('staging-cache', 'Deployment')}), self.assertRaisesRegex(ValueError, 'external staging'):
            self.install(bundle, limits, True)
        self.assertFalse(self.k.writes)

    def test_scaling_active_does_not_prove_rollout(self):
        def scaling(*args, obj=None):
            if args[0] == 'wait':
                self.k.deps['gateway']['spec']['replicas'] = 3
            if args[0] == 'rollout' and self.k.deps['gateway']['spec']['replicas'] == 3:
                raise TimeoutError('only two available')
            return self.k(*args, obj=obj)

        with self.assertRaisesRegex(TimeoutError, 'only two available'):
            self.install(services('gateway', 'highs'), LIMITS, False, scaling)
        self.assertNotIn('highs', self.k.deps)

    def test_static_control(self):
        fixed = services('eval-a', 'eval-b', limits={})
        self.install(fixed, {}, True)
        self.assertFalse(self.k.writes)
        self.install(fixed, {}, False)
        self.assertEqual(self.k.rollouts, ['deployment/eval-a', 'deployment/eval-b'])
        self.k.writes.clear()
        self.install(fixed, {}, False)
        self.k.deps['eval-b']['spec']['template']['spec']['containers'][0]['image'] = 'changed'
        for preflight in (True, False):
            with self.assertRaisesRegex(ValueError, 'fenced evaluator'):
                self.install(fixed, {}, preflight)
        self.assertFalse(self.k.writes)
        self.install(services('gateway', 'scaler', limits={}), {}, False)
        self.assertEqual(self.k.rollouts[-2:], ['deployment/gateway', 'deployment/scaler'])
        self.k.deps['gateway']['spec']['replicas'] = 1
        self.install(services('gateway', limits={}), {}, False)
        self.assertEqual(self.k.deps['gateway']['spec']['replicas'], 2)
        self.assertEqual(self.k.writes[-2:], [('repair', 'gateway'), ('fixed', 'gateway')])
        self.k.deps['eval-a']['spec']['replicas'] = 0
        with self.assertRaisesRegex(ValueError, 'ownership or scale'):
            self.install(fixed, {}, True)


if __name__ == '__main__':
    unittest.main()
