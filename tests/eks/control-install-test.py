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
NS = 'hydra-fleet'
GROWTH = LIMITS | capacity['listenerMax']
# Placement order is deliberately not lexical. One warm, one cold.
WORKERS = [{'name': 'worker-b', 'uid': 'uid-b', 'claimant': 'b', 'baseline': True},
           {'name': 'worker-a', 'uid': 'uid-a', 'claimant': 'a', 'baseline': False}]
SCALER = {'history': 'ledger', 'wireHistory': 'wire', 'scope': 'scope', 'workers': WORKERS, 'intervalMs': 1000}


def resource(name, kind, **spec):
    meta = {'name': name, 'namespace': NS, 'labels': {'hydra.io/control-scaling': 'cpu-v1'}}
    return {'apiVersion': 'v1', 'kind': kind, 'metadata': meta, 'spec': spec}


def workload(name, worker=None):
    labels = {'app': name} if not worker else {
        'hydra.io/autoscale': 'true', 'hydra.io/claimant': worker['claimant'], 'hydra.io/worker': name}
    containers = [{'name': 'worker' if worker else name, 'image': 'builder' if worker else 'control'}]
    if name == 'gateway':
        containers.append({'name': 'proxy', 'image': 'control'})
    init = {'name': 'object-cache' if worker else 'prepare', 'image': 'control'}
    pod = {'containers': containers, 'initContainers': [init]}
    dep = resource(name, 'Deployment', selector={'matchLabels': labels},
                   strategy={'type': 'Recreate' if worker or name.startswith('eval-') else 'RollingUpdate'},
                   template={'metadata': {'labels': labels.copy()}, 'spec': pod})
    if name in ('highs', 'staging-cache'):
        return dep, None
    data = {'config': 'public'}
    ref = {'name': name + '-1234567890'}
    volume = {'name': 'config', 'configMap': ref}
    if worker:
        notes = {'hydra.io/history': 'wire', 'hydra.io/scope': 'scope'}
        dep['metadata'].update(labels=labels.copy(), annotations=notes)
        dep['spec']['replicas'] = int(worker['baseline'])
        data = {'worker.json': name}
        volume['name'] = 'worker'
    elif name == 'scaler':
        data = {'scaler.json': json.dumps(SCALER)}
        volume = {'name': name, 'projected': {'sources': [{'configMap': ref}]}}
    elif name.startswith('eval-'):
        data = {'evaluator.json': 'journal_' + name[-1]}
    pod['volumes'] = [volume, {'name': 'postgres', 'secret': {'secretName': 'postgres-' + name}}]
    return dep, {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {**ref, 'namespace': NS},
                 'immutable': True, 'data': data}


def services(*names, limits=LIMITS):
    items, supporting = [], []
    for name in names:
        evaluator = name.startswith('eval-')
        dep, cm = workload(name)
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
        if cm:
            supporting.append(cm)
        if limits or not evaluator:
            supporting.append(resource(name, 'PodDisruptionBudget'))
    return {'kind': 'List', 'items': items + supporting}


class Cluster:
    def __init__(self, *, release_state='deployed', status_override=None):
        self.deps, self.hpas, self.objects = {}, {}, {}
        self.releases, self.history = {}, {}
        self.events, self.writes = [], []
        self.orphans = []
        self.pause = False
        self.admission = False
        self.release_state = release_state
        self.status_override = status_override or {}  # status may disagree with the stored release

    def store(self, item, uid=None):
        kind, meta = item['kind'], item['metadata']
        name = meta['name']
        meta['uid'] = uid or 'uid-' + name
        if kind == 'Deployment':
            item['spec']['template']['defaulted'] = True
            self.deps[name] = item
        elif kind == 'HorizontalPodAutoscaler':
            self.hpas[name] = item
        else:
            self.objects[kind, name] = item

    def helm(self, *args, obj=None):
        if args == ('list', '--max', '0', '-o', 'json'):
            return [{'name': name, 'namespace': NS, 'revision': str(status['version']),
                     'chart': 'hydra-grouped-0.1.0', 'status': status['info']['status']}
                    for name, status in self.releases.items()]
        if args[0] == 'history':
            assert args[2] == '--max' and int(args[3]) > 0 and args[4:] == ('-o', 'json')
            if args[1] not in self.history:
                return None
            return deepcopy(self.history[args[1]][-int(args[3]):])
        if args[:2] == ('get', 'metadata'):
            status = self.releases[args[2]]
            return {'name': args[2], 'namespace': NS, 'chart': 'hydra-grouped', 'version': '0.1.0',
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
                                                      'meta.helm.sh/release-namespace': NS})
            if kind == 'Deployment':
                assert not obj.get('externalScale') and not name.startswith('eval-')
                assert item['spec']['replicas'] == 2
                if name in self.deps:
                    assert meta['uid'] == self.deps[name]['metadata']['uid']
                    assert self.deps[name]['spec']['replicas'] == 2
                else:
                    assert 'uid' not in meta
                self.writes.append(('fixed', name))
            elif kind == 'HorizontalPodAutoscaler':
                assert len(obj['resources']) == 1 and obj['component'] == name + '-scale'
                assert self.events[-2] == ('rollout', 'deployment/' + name)
                if self.pause:
                    raise InterruptedError
                self.writes.append(('hpa', name))
            self.store(item)
        revision = self.releases.get(release, {}).get('version', 0) + 1
        rows = self.history.setdefault(release, [])
        if rows:
            rows[-1]['status'] = 'superseded'
        rows.append({'revision': revision, 'chart': 'hydra-grouped-0.1.0', 'status': 'deployed'})
        self.releases[release] = {'name': release, 'namespace': NS, 'version': revision, 'apply_method': 'ssa',
                                  'info': {'status': self.release_state}, 'config': deepcopy(obj), 'manifest': manifest}

    def __call__(self, *args, obj=None):
        if args == ('get', 'secrets', '--field-selector=type=helm.sh/release.v1', '-o', 'json'):
            return {'items': [{'metadata': {'name': name}} for name in self.history]}
        if args[:3] == ('get', 'replicasets,pods', '-l'):
            assert args[3] in ('app.kubernetes.io/name=eval-a', 'app.kubernetes.io/name=eval-b')
            return {'items': self.orphans}
        if args[0] == 'get':
            assert args[2:] == ('-o', 'json')  # a filter can hide a competing writer
            aliases = {'deployments': 'deployment', 'hpa': 'horizontalpodautoscaler', 'configmaps': 'configmap'}
            kinds = aliases.get(args[1], args[1]).split(',')
            inventory = [*self.deps.values(), *self.hpas.values(), *self.objects.values()]
            return {'items': [deepcopy(o) for o in inventory if o['kind'].lower() in kinds]}
        if args == ('create', '-f', '-', '-o', 'json'):
            assert isinstance(obj, dict)
            name = obj['metadata']['name']
            assert obj['kind'] == 'Deployment' and name not in self.deps
            assert obj['spec']['replicas'] == (1 if name.startswith('eval-') and 'labels' not in obj['metadata'] else 2)
            self.store(deepcopy(obj))
            assert self.releases['hydra-' + name]['config']['externalScale']
            self.writes.append(('seed', name))
            self.events.append(('seed', name))
            return deepcopy(self.deps[name])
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
                return deepcopy(dep) if self.admission else {'spec': {'template': template}}
            assert not name.startswith('eval-')
            assert self.releases['hydra-' + name]['config']['externalScale']
            dep['spec']['template'] = template
            self.writes.append(('template', name))
        elif args[:2] == ('rollout', 'status'):
            self.events.append(('rollout', args[2]))
        elif args[:2] == ('wait', '--for=condition=ScalingActive'):
            self.events.append(('active', args[2]))
        else:
            raise AssertionError(args)


class Operator(unittest.TestCase):
    def setUp(self):
        self.k = Cluster()
        self.enterContext(patch.dict(os.environ, HYDRA_GROUPED_CHART='/chart', HYDRA_RECORD='/state/receipt'))
        self.pins = {w['name']: w['uid'] for w in WORKERS}
        placements = [{'id': w['name'], 'claimant': w['claimant']} for w in WORKERS]
        queue = {'wireHistory': 'wire', 'scope': 'scope', 'destination': {'ledgerHistory': 'ledger'},
                 'rule': {'placements': placements}}
        self.saved = {'version': 2, 'receipt_a': {'managedWarmQueue': queue}}
        files = {Path(BUDGET): capacity, Path('/state/receipt'): self.saved,
                 Path('/state/worker-deployments.json'): self.pins}
        self.enterContext(patch.object(Path, 'is_file', return_value=True))
        self.enterContext(patch.object(Path, 'is_symlink', return_value=False))
        self.enterContext(patch.object(Path, 'read_text', lambda p: json.dumps(files[p])))

    def workers(self):
        items = []
        for worker in WORKERS:
            dep, cm = workload(worker['name'], worker)
            items.extend((dep, cm))
            self.k.store(deepcopy(cm))
            live = deepcopy(dep)
            self.k.store(live, worker['uid'])
            live['metadata']['labels'].update({'hydra.io/activation': 'active-2', 'hydra.io/scale-revision': 'active-3'})
            live['spec']['template']['metadata']['labels']['hydra.io/activation'] = 'active-2'
        return items

    def install(self, bundle, limits=LIMITS, *, preflight=False, kube=None, helm=None):
        control['install'](kube or self.k, bundle, limits, preflight, helm or self.k.helm)

    def refuse(self, reason, *args, **kwargs):
        self.assertRaisesRegex(ValueError, reason, self.install, *args, **kwargs)

    def cli(self, phase, bundle=None, *, limits=LIMITS, k3s=False):
        command = ['k3s', 'kubectl'] if k3s else ['kubectl', '--context', 'example']
        helm = ['helm'] if k3s else ['helm', '--kube-context', 'example']

        def run(argv, **kwargs):
            self.assertTrue(kwargs['check'])
            obj = json.loads(kwargs['input']) if kwargs['input'] else None
            is_helm = argv[0] == 'helm'
            prefix = (helm if is_helm else command) + ['-n', NS]
            self.assertEqual(argv[:len(prefix)], prefix)
            args = argv[len(prefix):]
            if phase == 'verify':
                self.assertIsNone(kwargs['input'])
                self.assertIn(args[0], ('get', 'list', 'history', 'status') if is_helm else ('get', 'patch'))
                if args[0] == 'patch':
                    self.assertEqual(args[6:], ['--dry-run=server', '-o', 'json'])
                    self.assertEqual(len(json.loads(args[5])), 2)
            if is_helm:
                if k3s:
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

        settings = {'control_cpu_targets': {name: 60 for name in LIMITS} if limits else None,
                    'listener_cpu_targets': {name: 60 for name in capacity['listenerMax']} if limits == GROWTH else None}
        argv = [PROGRAM, phase, BUDGET, *command, '-n', NS]
        stream = io.StringIO('' if bundle is None else json.dumps(bundle))
        with (patch('subprocess.run', run), patch.dict(os.environ, HYDRA_CONTROL=json.dumps(settings)),
              patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', stream)):
            if phase == 'verify':
                return control['main']()
            runpy.run_path(PROGRAM, run_name='__main__')


class Installer(Operator):
    def setUp(self):
        super().setUp()
        self.evals = services('eval-a', 'eval-b')

    def test_cli_namespace_and_serialization(self):
        cli = self.cli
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
        with patch.dict(os.environ, KUBECONFIG=''), self.assertRaisesRegex(SystemExit, 'K3s kubeconfig'):
            cli('apply', self.evals, k3s=True)
        with patch.dict(os.environ, KUBECONFIG='/etc/rancher/k3s/k3s.yaml'):
            cli('apply', services('gateway'), k3s=True)
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('seed', 'eval-b'),
                                         ('seed', 'gateway'), ('hpa', 'gateway')])

    def test_staging_rejects_incomplete_or_conflicting_history(self):
        self.k.releases['hydra-network'] = {'version': 1, 'info': {'status': 'pending-install'}}
        self.refuse('incomplete Helm', self.evals, preflight=True)
        self.k.releases.clear()
        bundle = services('gateway')
        self.install(bundle)
        self.install(bundle)
        self.k.events.clear()
        rows = self.k.history['hydra-gateway']
        for bad in ('pending-upgrade', 'deployed', 'unknown', 'failed', 'uninstalled', 'deleted'):
            with self.subTest(bad=bad), patch.dict(rows[0], status=bad):
                self.refuse('history', bundle)
                self.refuse('history', self.evals, preflight=True)
        for bad in (rows[1:], [rows[0], *rows], rows[::-1], []):
            with patch.dict(self.k.history, {'hydra-gateway': bad}):
                self.refuse('history', bundle)
        self.assertFalse(self.k.events)

        def competing(*args, obj=None):
            result = self.k.helm(*args, obj=obj)
            if obj:
                rows[-2]['status'] = 'deployed'
            return result

        self.refuse('history', bundle, helm=competing)
        self.assertEqual(self.k.events, [('upgrade', 'gateway')])

    def test_lost_hpa_reuses_release_and_never_reseeds(self):
        bundle = services('gateway')
        self.install(bundle)
        self.k.deps['gateway']['spec']['replicas'] = 3
        del self.k.hpas['gateway']
        self.k.events.clear()
        with patch.dict(self.k.deps, clear=True):
            self.refuse('incomplete Helm', bundle)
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
            self.refuse('Missing deployment membership', self.evals, preflight=preflight)
        self.assertFalse(self.k.events)

    def test_lost_scaler_requires_original_worker_bindings(self):
        for limits in ({}, LIMITS):
            self.k = Cluster()
            self.workers()
            bundle = services('scaler', limits=limits)
            dep, cm, _ = bundle['items']
            ref = dep['spec']['template']['spec']['volumes'][0]['projected']['sources'][0]['configMap']
            self.install(bundle, limits)
            self.install(bundle, limits)  # original UID now in the release
            del self.k.deps['scaler']
            self.k.events.clear()
            ref['name'] = cm['metadata']['name'] = 'scaler-0123456789'
            for override in ({'scope': 'other'}, {'workers': WORKERS[1:]},
                             {'workers': [w | {'uid': 'other'} for w in WORKERS]}):
                cm['data'] = {'scaler.json': json.dumps(SCALER | override)}
                self.refuse('worker pins', bundle, limits)
            cm['data'] = {'scaler.json': json.dumps(SCALER | {'intervalMs': 2000})}
            with patch.dict(self.pins, clear=True):
                self.refuse('worker pins', bundle, limits)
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
            with self.subTest(state=state):
                self.refuse('Unconfirmed Helm', self.evals)
            self.refuse('incomplete Helm', self.evals)
            self.assertEqual(self.k.events, [('install', 'eval-a')])
            self.assertFalse(self.k.writes)

    def test_independent_status_must_match_the_write(self):
        for field, bad in [('name', 'other'), ('manifest', ''), ('version', 2), ('info', {'status': 'failed'})]:
            self.k = Cluster(status_override={field: bad})
            with self.subTest(field=field):
                self.refuse('Unconfirmed Helm', self.evals)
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
        with patch.dict(self.k.releases, clear=True):
            self.refuse('Missing Helm', bundle, {})
        with patch.dict(self.k.deps, clear=True):
            self.refuse('membership', bundle, {})
        self.assertFalse(self.k.events)
        self.assertFalse(self.k.writes)

    def test_no_recreation_during_upgrade(self):
        bundle = services('gateway', limits={})
        self.install(bundle, {})
        self.k.events.clear()

        def replaced(*args, obj=None):
            result = self.k.helm(*args, obj=obj)
            if args[0] == 'upgrade':
                self.k.objects['PodDisruptionBudget', 'gateway']['metadata']['uid'] = 'replacement'
            return result

        self.refuse('Unexpected replacement', bundle, {}, helm=replaced)
        self.assertEqual(self.k.events, [('upgrade', 'gateway')])

    def test_keep_superseded_config_and_reject_unsafe_reuse(self):
        bundle = services('gateway', limits={})
        self.install(bundle, {})
        self.k.events.clear()
        old = self.k.objects['ConfigMap', 'gateway-1234567890']
        new = deepcopy(bundle)
        new['items'][1]['metadata']['name'] = 'gateway-0123456789'
        new['items'][0]['spec']['template']['spec']['volumes'][0]['configMap']['name'] = 'gateway-0123456789'
        for record, key, bad in [(old, 'immutable', False), (old, 'data', {'config': 'drift'}),
                                 (old['metadata']['annotations'], 'helm.sh/resource-policy', '')]:
            with self.subTest(key=key), patch.dict(record, {key: bad}), self.assertRaisesRegex(ValueError, 'contents'):
                self.install(new, {})
        self.assertFalse(self.k.events)
        self.install(new, {})
        self.assertIn(('ConfigMap', 'gateway-1234567890'), self.k.objects)
        with patch.dict(old, immutable=False):
            self.refuse('contents', bundle, {})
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

            with self.subTest(kind=kind):
                self.refuse('Incomplete', self.evals, kube=partial)
        for duplicate in services('gateway')['items']:
            bundle = services('gateway')
            bundle['items'].append(duplicate)
            self.refuse('Ambiguous', bundle)
        self.assertFalse(self.k.writes)

    def test_duplicate_live_scaling_objects_never_seed_listeners(self):
        self.install(services('gateway'))
        self.k.writes.clear()
        for objects in (self.k.deps, self.k.hpas):
            with patch.dict(objects, duplicate=objects['gateway']):
                self.refuse('Ambiguous', self.evals)
            self.assertFalse(self.k.writes)

    def test_orphaned_replicaset(self):
        self.k.orphans = [{'kind': 'ReplicaSet'}]
        self.refuse('orphaned resources', self.evals)
        self.assertFalse(self.k.writes)

    def test_listener_replay_never_rolls_or_resizes(self):
        self.listener_replay(LIMITS)

    def listener_replay(self, limits):
        bundle = services('eval-a', 'eval-b', limits=limits)
        self.install(bundle, limits, preflight=True)
        self.assertFalse(self.k.writes)
        self.install(bundle, limits)
        self.assertEqual(self.k.writes, [('seed', 'eval-a'), ('seed', 'eval-b')])
        self.assertEqual([target for event, target in self.k.events if event == 'rollout'],
                         ['deployment/eval-a', 'deployment/eval-b'])
        self.k.writes.clear()
        self.install(bundle, limits)
        for count in (1, 3) if limits else (0,):
            with patch.dict(self.k.deps['eval-a']['spec'], replicas=count):
                self.refuse('ownership or scale', bundle, limits, preflight=True)
        # Reject drift in either the render or the live listener.
        dep = bundle['items'][1] if limits else self.k.deps['eval-b']
        dep['spec']['template']['spec']['containers'][0]['image'] = 'changed'
        for preflight in (True, False):
            self.refuse('fenced evaluator', bundle, limits, preflight=preflight)
        self.assertFalse(self.k.writes)

    def test_static_control(self):
        self.listener_replay({})
        self.k.events.clear()
        self.install(services('gateway', 'scaler', limits={}), {})
        self.assertEqual(self.k.events, [('install', 'gateway'), ('rollout', 'deployment/gateway'),
                                         ('install', 'scaler'), ('rollout', 'deployment/scaler')])
        self.k.deps['gateway']['spec']['replicas'] = 1
        self.install(services('gateway', limits={}), {})
        self.assertEqual(self.k.deps['gateway']['spec']['replicas'], 2)
        self.assertEqual(self.k.writes[-2:], [('repair', 'gateway'), ('fixed', 'gateway')])

    def test_conflicting_autoscalers_and_foreign_ownership(self):
        bundle = services('gateway', 'scaler', 'staging-cache')
        self.install(bundle)
        self.assertEqual(list(self.k.hpas), ['gateway'])
        self.k.writes.clear()
        hpa = self.k.hpas['gateway']
        for target in ('eval-a', 'worker-b', 'coordinator', 'scaler'):
            hpa['spec']['scaleTargetRef']['name'] = target
            self.refuse('Unexpected autoscaler', self.evals, preflight=True)
        hpa['spec']['scaleTargetRef']['name'] = 'gateway'
        self.refuse('Unexpected autoscaler', self.evals, {}, preflight=True)
        self.k.hpas.clear()
        self.refuse('Cannot revert', self.evals, {}, preflight=True)
        self.k.deps['gateway']['metadata']['labels'].clear()
        self.refuse('ownership or scale', self.evals, preflight=True)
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
        # Production-profile overlay idea: Rio Build 59e832144, not a code port.
        limits = GROWTH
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
        self.k.events.clear()
        container = bundle['items'][0]['spec']['template']['spec']['containers'][0]
        with patch.dict(container, image='changed'):
            self.refuse('fenced evaluator', bundle, limits, preflight=True)
        self.assertFalse(self.k.events)
        for bad in ('Max', 'Min', None):
            for obj in (self.k.hpas['eval-a'], bundle['items'][1]):
                with patch.dict(obj['spec'], behavior={'scaleDown': {'selectPolicy': bad}}):
                    self.refuse('Unsafe evaluator scale-down', bundle, limits)
        self.refuse('Unexpected autoscaler', self.evals, preflight=True)
        self.refuse('external staging', services('staging-cache'), limits)
        with patch.dict(self.k.deps, {'staging-cache': resource('staging-cache', 'Deployment')}):
            self.refuse('external staging', bundle, limits, preflight=True)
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

class Verification(Operator):
    def setUp(self):
        super().setUp()
        self.fleet()

    def fleet(self, limits=LIMITS, upgrade=False):
        self.k = Cluster()
        self.limits = limits
        bundle = services('eval-a', 'eval-b', 'scaler', 'coordinator', 'gateway', 'highs', limits=limits)
        workers = self.workers()
        account = resource('hydra-cache-writer', 'ServiceAccount')
        account['metadata']['annotations'] = {'azure.workload.identity/client-id': 'writer'}
        bundle['items'].append(account)
        for obj in bundle['items'] + workers:
            name = obj['metadata']['name']
            if obj['kind'] == 'Deployment' and name not in ('scaler', 'coordinator'):
                bundle['items'].append(resource(name, 'Service', selector=obj['spec']['selector']['matchLabels'],
                                                ports=[{'port': 20060}]))
        self.install(bundle, limits)
        if upgrade:
            self.install(bundle, limits)
        bundle['items'].extend(workers)
        self.bundle = bundle
        self.pods = {}
        for name, dep in self.k.deps.items():
            self.pods[name] = dep['spec']['template']['spec']
            dep['metadata']['generation'] = 4
            if name in limits:
                dep['spec']['replicas'] = limits[name]
            count = dep['spec']['replicas']
            dep['status'] = {'observedGeneration': 4}
            if count:
                dep['status'].update(replicas=count, readyReplicas=count,
                                     updatedReplicas=count, availableReplicas=count)

    def verify(self):
        self.cli('verify', self.bundle, limits=self.limits)

    def test_fixed_elastic_and_listener_growth_at_idle(self):
        self.verify()
        for limits in ({}, GROWTH):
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

    def test_provider_bindings_are_live(self):
        annotations = self.k.objects['ServiceAccount', 'hydra-cache-writer']['metadata']['annotations']
        with patch.dict(annotations, {'azure.workload.identity/client-id': 'reader'}):
            self.assertRaisesRegex(ValueError, 'service account', self.verify)
        self.k.admission = True
        sidecar = self.pods['worker-a']['initContainers'][0]
        with patch.dict(sidecar, env=[{'name': 'AZURE_CLIENT_ID', 'value': 'reader'}]):
            self.assertRaisesRegex(ValueError, 'mounts', self.verify)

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
        self.k.admission = True
        with patch.dict(self.pods['eval-b'], volumes=self.pods['eval-a']['volumes']):
            self.assertRaisesRegex(ValueError, 'mounts', self.verify)

    def test_roles_images_activation_and_status(self):
        deps, pods = self.k.deps, self.pods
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
            changed = SCALER | {key: WORKERS[::-1] if key == 'workers' else 'wrong'}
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
