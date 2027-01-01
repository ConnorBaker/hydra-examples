"""Real chart, Kubernetes admission, SSA and Helm storage. No execution nodes."""

import json
import os
import runpy
import subprocess
import sys
from copy import deepcopy
from functools import cache
from hashlib import sha256
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

_, script, budget, profiles, profile = sys.argv
# Only run from the isolated Nix derivation, never against the user's cluster.
assert os.environ['NIX_BUILD_TOP'] and Path(os.environ['KUBECONFIG']) == Path.cwd() / 'config'
command = ['kubectl', '--context', 'trial', '-n', 'hydra-fleet']
control = runpy.run_path(script)
kube, helm = control['clients'](command)
trial = json.loads(Path(profiles).read_text())[profile]
fleet, settings = trial['fleet'], trial['settings']
os.environ['HYDRA_CONTROL'] = json.dumps(settings)
capacity = json.loads(Path(budget).read_text())
limits = {} if profile in ('fixed', 'regular') else capacity['maxReplicas']
if profile == 'growth':
    limits = limits | capacity['listenerMax']
record = Path(os.environ['HYDRA_RECORD'])
checkpoint = Path('worker-deployments.json')
refuses = TestCase().assertRaisesRegex


def cli(phase, bundle=None, error=None):
    p = subprocess.run([sys.executable, '-IB', script, phase, budget, *command], text=True, capture_output=True,
                       input=json.dumps(bundle), timeout=60)
    assert p.returncode == int(error is not None) and (not error or error in p.stderr), (phase, p.stderr)


def ready(dep):
    # No controllers. Publish the missing status only; kubectl still checks it.
    count = dep['spec']['replicas']
    status = dict.fromkeys(['replicas', 'readyReplicas', 'availableReplicas', 'updatedReplicas'], count)
    status['observedGeneration'] = dep['metadata']['generation']
    kube('patch', 'deployment', dep['metadata']['name'], '--subresource=status', '--type=merge',
         '-p', json.dumps({'status': status}))


def progressing(*args, obj=None):
    if args[0] == 'patch' and '--dry-run=server' not in args:
        name = args[2]
        assert name not in ('eval-a', 'eval-b')
        current = kube('get', 'deployment', name, '-o', 'json')
        guard, *steps = json.loads(args[5])
        assert guard == {'op': 'test', 'path': '/metadata/uid', 'value': current['metadata']['uid']}
        if name in limits:
            assert len(steps) == 1 and steps[0]['path'] == '/spec/template'
        else:
            assert steps == [{'op': 'test', 'path': '/spec/replicas', 'value': current['spec']['replicas']},
                             {'op': 'replace', 'path': '/spec/replicas', 'value': 2}]
    if args[0] == 'rollout':
        ready(kube('get', args[2], '-o', 'json'))
    elif args[0] == 'wait':
        active = {'conditions': [{'type': 'ScalingActive', 'status': 'True'}]}
        kube('patch', args[2], '--subresource=status', '--type=merge', '-p', json.dumps({'status': active}))
    if args[0] in ('wait', 'rollout'):
        args = (*args[:-1], '--timeout=10s')
    return kube(*args, obj=obj)


def install(phase, client=progressing, releases=helm):
    control['install'](client, fleet[phase], limits, False, releases)


def items():
    return {'kind': 'List', 'items': [obj for bundle in fleet.values() for obj in bundle['items']]}


def change_config(field, change):
    cm, = [o for o in fleet['control']['items'] if field in o.get('data', {})]
    config = json.loads(cm['data'][field])
    change(config)
    cm['data'][field] = json.dumps(config, sort_keys=True, separators=(',', ':'))
    old = cm['metadata']['name']
    digest = sha256(json.dumps(cm['data'], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    new = old.rsplit('-', 1)[0] + '-' + digest[:10]
    assert new != old
    fleet['control'] = json.loads(json.dumps(fleet['control']).replace(old, new))
    return old, new


def uids():
    return {d['metadata']['name']: d['metadata']['uid'] for d in kube('get', 'deployments', '-o', 'json')['items']}


def verify_readbacks():
    # Freeze the real client's read results for single-field faults. No synthetic
    # chart, admission defaults or release store. Even dry-run admission can lie:
    # actual mount/role comparisons must reject drift independently of it.
    @cache
    def read(*args):
        if args[0] == 'patch':
            assert args[6:] == ('--dry-run=server', '-o', 'json')
        else:
            assert args[0] == 'get' and args[2:] == ('-o', 'json')
        return kube(*args)

    @cache
    def release(*args):
        assert args[0] in ('list', 'history', 'get', 'status')
        return helm(*args)

    def verify():
        control['verify'](read, items(), limits, release)

    def preflight():
        control['install'](read, fleet['evals'], limits, True, release)

    def reject(obj, *changes, before=False):
        for change in changes:
            with patch.dict(obj, change):
                with refuses(ValueError, '.'):
                    verify()
                if before:
                    with refuses(ValueError, '.'):
                        preflight()

    verify()
    preflight()
    objects = read('get', 'deployments', '-o', 'json')
    deps = {o['metadata']['name']: o for o in objects['items']}
    pods = {n: d['spec']['template']['spec'] for n, d in deps.items()}
    reject(deps['scaler']['metadata']['annotations'], {'meta.helm.sh/release-name': 'foreign'},
           {'meta.helm.sh/release-namespace': 'other'}, before=True)
    # Deployment ownership differs on the fixed and autoscaled profiles.
    reject(deps['scaler']['metadata']['labels'], {'app.kubernetes.io/managed-by': 'other'}, before=True)
    reject(deps['eval-a']['spec'], {'replicas': 0}, {'replicas': 4}, before=True)
    for name, dep in deps.items():
        reject(objects, {'items': [v for k, v in deps.items() if k != name]})
        reject(dep['spec'], {'paused': True})
        reject(dep['status'], {'observedGeneration': 0}, {'replicas': 4}, {'updatedReplicas': 77})
        for container in pods[name]['containers'] + pods[name].get('initContainers', []):
            reject(container, {'image': 'foreign:tag'}, {'name': 'foreign'}, {'command': ['wrong']})
    for name in ('gateway', 'scaler', 'coordinator', 'eval-a', next(iter(pins))):
        foreign = deepcopy(deps[name])
        foreign['metadata']['name'] = 'other'
        reject(objects, {'items': [*deps.values(), foreign]})
    # A webhook rewriting both the live template and the dry run cannot
    # redirect the standby to the primary's journal.
    def admitted(*args):
        return deps[args[2]] if args[0] == 'patch' else read(*args)

    with patch.dict(pods['eval-b'], volumes=pods['eval-a']['volumes']), refuses(ValueError, 'mounts'):
        control['verify'](admitted, items(), limits, release)
    network = read('get', 'service,serviceaccount', '-o', 'json')['items']
    for obj in network:
        if obj['kind'] == 'Service' and obj['metadata']['name'] == 'eval-a':
            reject(obj['spec'], {'selector': {'app': 'other'}}, {'ports': [{'port': 20061}]})
        if obj['kind'] == 'ServiceAccount' and obj['metadata']['name'] == 'hydra-cache-writer':
            reject(obj['metadata']['annotations'], {'azure.workload.identity/client-id': 'foreign'})
    for obj in read('get', 'hpa', '-o', 'json')['items']:
        spec = obj['spec']
        reject(spec, {'metrics': []}, {'maxReplicas': 1})
        for other in ('worker-b', 'eval-b', 'coordinator', 'scaler'):
            if other != obj['metadata']['name']:
                reject(spec['scaleTargetRef'], {'name': other}, before=True)
        if obj['metadata']['name'].startswith('eval-'):
            for bad in ('Min', 'Max', None):
                reject(spec['behavior']['scaleDown'], {'selectPolicy': bad}, before=True)
    if limits:
        hpas = read('get', 'hpa', '-o', 'json')
        reject(hpas, {'items': hpas['items'][1:]})
        with patch.dict(hpas, items=[]), refuses(ValueError, 'revert an elastic'):
            control['inventory'](read, {})
    if profile == 'growth':
        desired = next(o for o in fleet['evals']['items'] if o['kind'] == 'HorizontalPodAutoscaler')
        with patch.dict(desired['spec']['behavior']['scaleDown'], selectPolicy='Max'), refuses(ValueError, 'Unsafe'):
            preflight()
        with patch.dict(objects, items=[*deps.values(), {'kind': 'Deployment', 'metadata': {'name': 'staging-cache'}}]), \
                refuses(ValueError, 'external staging'):
            preflight()
    configs = read('get', 'configmaps', '-o', 'json')
    expected = {o['metadata']['name'] for o in items()['items'] if o['kind'] == 'ConfigMap'}
    for cm in configs['items']:
        if cm['metadata']['name'] in expected:
            reject(cm, {'data': {}}, {'immutable': False}, {'binaryData': {'k': 'MQ=='}})
            reject(configs, {'items': [o for o in configs['items'] if o is not cm]})
            if 'scaler.json' in cm['data']:
                original = json.loads(cm['data']['scaler.json'])
                for field in ('wireHistory', 'scope', 'history', 'workers'):
                    value = original['workers'][::-1] if field == 'workers' else 'foreign'
                    reject(cm['data'], {'scaler.json': json.dumps(original | {field: value})})
    status = release('status', 'hydra-scaler', '-o', 'json')
    reject(status, {'name': 'other'}, {'namespace': 'other'}, {'version': 0}, {'manifest': ''},
           {'apply_method': 'csa'}, *({'info': {'status': x}} for x in ('pending-install', 'failed', 'uninstalled')))
    reject(status['config'], {'externalScale': True})
    reject(release('history', 'hydra-scaler', '--max', '3', '-o', 'json')[0], {'status': 'deployed'}, before=True)
    members = read('get', 'configmap,deployment,poddisruptionbudget', '-o', 'json')['items']
    config = next(o for o in members if 'scaler.json' in o.get('data', {}))
    for bad in ({'immutable': False}, {'data': {}}, {'metadata': config['metadata'] | {'annotations': {}}}):
        with patch.dict(config, bad), refuses(ValueError, 'contents|ownership'):
            control['install'](read, fleet['control'], limits, False, release)
    if not limits:
        # Returning to the previous hash is safe only if the retained map
        # is still owned, immutable and protected from pruning.
        prior = next(o for o in members if o['metadata']['name'] == old)
        annotations = prior['metadata']['annotations']
        with patch.dict(annotations), refuses(ValueError, 'membership or contents'):
            del annotations['helm.sh/resource-policy']
            control['install'](read, original_control, limits, False, release)
    # A consistent Helm record can still refer to the wrong physical Deployment.
    uid = deps['scaler']['metadata']['uid']
    assert uid in status['manifest']
    reject(status, json.loads(json.dumps(status).replace(uid, 'foreign')))
    original = record.read_text()
    saved = json.loads(original)
    record.write_text(json.dumps(saved | {'version': 1}))
    with refuses(ValueError, 'inventory'):
        verify()
    saved['receipt_a']['managedWarmQueue']['rule']['placements'].reverse()
    record.write_text(json.dumps(saved))
    with refuses(ValueError, 'original worker bindings'):
        verify()
    record.write_text(original)
    worker = deps[next(iter(pins))]
    reject(worker['metadata'], {'uid': 'other'})
    reject(worker['metadata']['annotations'], {'hydra.io/history': 'old'})
    labels = worker['metadata']['labels']
    template = worker['spec']['template']['metadata']['labels']
    with patch.dict(labels, {'hydra.io/scale-revision': 'active-2'}):
        reject(labels, {'hydra.io/activation': 'active-1'})
        for marker in ('active-0', 'active-04', 'active-4', 'active-5'):
            with patch.dict(template, {'hydra.io/activation': marker}):
                reject(labels, {'hydra.io/activation': marker})
    if profile in ('growth', 'regular'):
        sidecar = pods[next(iter(pins))]['initContainers'][0]
        assert sidecar['name'] == 'object-cache'
        with patch.dict(sidecar, env=[]), refuses(ValueError, 'mounts'):
            control['verify'](admitted, items(), limits, release)
    verify()
    print(profile, 'refused changed history, account, role, journal, mounts, routes and stale workload evidence')


# The installer uses the presence of targets to select its scale limits. Check
# the actual CPU policy separately, including missing, extra and duplicate HPAs.
controls, listeners = settings['control_cpu_targets'], settings['listener_cpu_targets']
assert (controls is None) == (profile in ('fixed', 'regular'))
assert (listeners is not None) == (profile == 'growth')
if controls is not None:
    assert set(controls) == {'gateway', 'coordinator', 'highs'}
if listeners is not None:
    assert set(listeners) == {'eval-a', 'eval-b'}
targets = (controls or {}) | (listeners or {})
hpas = [o for o in items()['items'] if o['kind'] == 'HorizontalPodAutoscaler']
assert sorted(o['metadata']['name'] for o in hpas) == sorted(targets)
for hpa in hpas:
    name, spec = hpa['metadata']['name'], hpa['spec']
    assert spec['scaleTargetRef']['name'] == name and spec['maxReplicas'] == limits[name]
    assert type(targets[name]) is int and 40 <= targets[name] <= 90
    assert spec['metrics'] == [{'type': 'Resource', 'resource': {
        'name': 'cpu', 'target': {'type': 'Utilization', 'averageUtilization': targets[name]}}}]

cli('unstarted')
if not limits:
    kube('create', 'secret', 'generic', 'unlisted', '--type=helm.sh/release.v1')
    cli('unstarted', error='Unexpected Helm history')
    kube('delete', 'secret', 'unlisted', '--wait=false')
    kube('run', 'orphan', '--image=example.invalid/orphan:never', '--labels=app.kubernetes.io/name=eval-a',
         '--restart=Never')
    cli('preflight', fleet['evals'], 'orphaned resources')
    kube('delete', 'pod', 'orphan', '--wait=false', '--grace-period=0', '--force')
cli('preflight', fleet['evals'])
if profile == 'elastic':
    def interrupted(*args, obj=None):
        if args[:2] == ('install', 'hydra-highs-scale'):
            raise InterruptedError('before HPA')
        return helm(*args, obj=obj)

    with refuses(InterruptedError, 'before HPA'):
        install('foundation', releases=interrupted)
    seeded = uids()
    assert set(seeded) == {'highs'}
    kube('scale', 'deployment/highs', '--replicas=3')
install('foundation')
if profile == 'elastic':
    assert seeded['highs'] == uids()['highs'] and kube('get', 'deployment', 'highs', '-o', 'json')['spec']['replicas'] == 3
cli('unstarted', error='no Helm releases')
confirmed = set()


def confirm(*args, obj=None):
    response = helm(*args, obj=obj)
    if args[0] == 'status' and response['info']['status'] == 'deployed':
        confirmed.add(args[1])
    return response


def seed(*args, obj=None):
    if args[0] == 'create':
        confirmed.remove('hydra-' + obj['metadata']['name'])
    return progressing(*args, obj=obj)


install('evals', seed, confirm)
schedule, = [o['data']['lane-a-schedule.json'] for o in items()['items'] if 'lane-a-schedule.json' in o.get('data', {})]
record.write_text(json.dumps({'version': 2, 'receipt_a': json.loads(schedule)}))


def workers(phase, error=None, fault=''):
    result = subprocess.run(['bash', os.environ['workerTrial'], profile, phase, fault], timeout=60,
                            input=json.dumps(fleet['builders']), text=True, capture_output=True)
    assert (result.returncode == 0 if not error else result.returncode and error in result.stderr), result.stderr
    patches = [json.loads(line) for line in result.stdout.splitlines()]
    assert not fault or all(mode == '--dry-run=server' for mode, _ in patches)
    return patches


if profile == 'fixed':
    for kind, create in [('cm', ['create', 'cm', 'orphan', '--from-literal=scaler.json={}']),
                          ('pod', ['run', 'orphan', '--image=example.invalid/orphan:never', '--restart=Never',
                                   '--labels=hydra.io/autoscale=true'])]:
        kube(*create)
        workers('check', 'Missing worker UID record')
        kube('delete', kind, 'orphan', '--wait=false', '--grace-period=0', '--force')
workers('install')
pins = json.loads(checkpoint.read_text())
assert pins == {k: v for k, v in uids().items() if k.startswith('worker-')}
for worker in pins:
    ready(kube('get', 'deployment', worker, '-o', 'json'))
workers('check')  # Absence of the scaler is not evidence of worker loss.
checkpoint.rename('original')
workers('check', 'Missing worker UID record')
checkpoint.write_text(json.dumps(pins | {next(iter(pins)): 'other'}))
workers('check', 'differ from the saved UIDs')
Path('original').replace(checkpoint)


def bind_workers(scaler):
    for row in scaler['workers']:
        row['uid'] = pins[row['name']]


change_config('scaler.json', bind_workers)
install('control')
workers('check')
cli('verify', items())
before = uids()
cli('preflight', fleet['evals'])
listener = next(o for o in fleet['evals']['items'] if o['kind'] == 'Deployment')
with patch.dict(listener['spec']['template']['spec']['containers'][0], image='other:changed'):
    cli('preflight', fleet['evals'], 'fenced evaluator')
    with refuses(ValueError, 'fenced evaluator'):
        install('evals')
# Production-shaped listener replay and scale preservation (Rio Build 59e832144).
for name in limits or ['gateway']:
    kube('scale', 'deployment/' + name, '--replicas=3' if limits else '--replicas=1')
original_control = deepcopy(fleet['control'])
old, new = change_config('gateway.json', lambda d: d['remote'].update(readinessBudgetMs=1244))
for section in ('foundation', 'evals', 'control'):
    install(section)
assert uids() == before
for name in (old, new):
    cm = kube('get', 'cm', name, '-o', 'json')
    assert cm['immutable'] and cm['metadata']['annotations']['helm.sh/resource-policy'] == 'keep'
    control['owner'](cm, 'gateway')
for name in limits or ['gateway']:
    assert kube('get', 'deployment', name, '-o', 'json')['spec']['replicas'] == (3 if limits else 2)
releases = helm('list', '-o', 'json')
assert len(releases) == 8 + len(limits) - int(profile == 'growth')
extra = {'hydra-network', 'hydra-highs'} if profile == 'elastic' else set()
assert all(row['status'] == 'deployed' and int(row['revision']) == 2 + (row['name'] in extra) for row in releases)
verify_readbacks()
print(profile, len(releases), 'real Helm releases: retained configuration, UIDs, ownership and scale verified', flush=True)
kube('delete', 'deployment', 'scaler', '--wait=false')
if limits:
    kube('delete', 'hpa', 'gateway', '--wait=false')
cli('verify', items(), 'Missing Deployment')
# Even a valid independent file cannot authorize a changed scaler history.
scaler = next(o['data'] for o in items()['items'] if 'scaler.json' in o.get('data', {}))
with patch.dict(scaler, {'scaler.json': json.dumps(json.loads(scaler['scaler.json']) | {'scope': 'changed'})}), \
        refuses(ValueError, 'worker pins'):
    install('control')
checkpoint.write_text(json.dumps(pins | {next(iter(pins)): 'replacement'}))
with refuses(ValueError, 'worker pins'):
    install('control')
checkpoint.write_text(json.dumps(pins))
checkpoint.rename('original')
with refuses(ValueError, 'worker pins'):
    install('control')
Path('original').rename(checkpoint)
install('control')
after = uids()
assert after.pop('scaler') != before.pop('scaler') and after == before
if limits:
    assert kube('get', 'deployment', 'gateway', '-o', 'json')['spec']['replicas'] == 3
cli('verify', items())
# Valid activation metadata must survive the server's dry-run too.
active = {'hydra.io/activation': 'active-1'}
labels = active | {'hydra.io/scale-revision': 'active-2'}
worker = 'worker-a' if profile == 'fixed' else next(iter(pins))
kube('patch', 'deployment', worker, '--type=merge', '-p', json.dumps({
    'metadata': {'labels': labels}, 'spec': {'template': {'metadata': {'labels': active}}}}))
ready(kube('get', 'deployment', worker, '-o', 'json'))
cli('verify', items())
print(profile, 'verified recovery without reseeding surviving targets', flush=True)

if profile == 'fixed':
    # Race a real scale against the repair, after its preview.
    def current():
        return kube('get', 'deployment', worker, '-o', 'json')

    desired = next(d for d in fleet['builders']['items'] if d['metadata']['name'] == worker)
    template = deepcopy(desired['spec']['template'])
    template['metadata']['labels'].update(active)

    def patched(phase, error=None):
        expected = [{'op': 'test', 'path': '/metadata/resourceVersion', 'value': current()['metadata']['resourceVersion']},
                    {'op': 'replace', 'path': '/spec/template', 'value': template}]
        preview = [['--dry-run=server', expected]]
        patches = workers(phase, error)
        assert patches == (preview if phase == 'preflight' else preview * 2 + [['write', expected]])

    patched('preflight')
    kube('set', 'image', 'deployment/' + worker, 'worker=example.invalid/drift:test')
    ready(current())
    drift = current()
    generation = drift['metadata']['generation']
    for marker in (generation, generation + 1):
        workers('preflight', 'Inconsistent Hydra activation labels',
                f'(.metadata.labels,.spec.template.metadata.labels)["hydra.io/activation"]="active-{marker}"')
    workers('apply', 'Unexpected ownership', '.metadata.labels["app.kubernetes.io/managed-by"]="Helm"')
    workers('apply', 'Missing worker generation', 'del(.metadata.generation)')
    # Isolate desired scale from stale status.
    workers('apply', 'Drain worker-a', '.spec.replicas=1')
    assert current() == drift
    patched('race', 'The request is invalid: the server rejected our request')
    scaled = current()
    assert scaled['spec']['replicas'] == 1 and scaled['spec']['template']['spec']['containers'][0]['image'].endswith('drift:test')
    patched('preflight', 'Drain worker-a')
    assert current() == scaled
    kube('scale', 'deployment/' + worker, '--replicas=0')
    ready(current())
    patched('repair')
    repaired = current()
    assert labels.items() <= repaired['metadata']['labels'].items()
    assert active.items() <= repaired['spec']['template']['metadata']['labels'].items()
    ready(repaired)
    cli('verify', items())
    print(profile, 'stale repair refused after concurrent scale; drained worker repaired with original activation')

# Inject a lost/contradictory response *after* a real Helm write. No listener
# may be created from an unconfirmed release or re-seeded from its history.
if not limits:
    def contradictory(*args, obj=None):
        result = helm(*args, obj=obj)
        if args[:2] == ('status', 'hydra-eval-a') and result['version'] == 3:
            result['info']['status'] = 'failed'
        return result

    rev = helm('get', 'metadata', 'hydra-eval-b', '-o', 'json')['revision']
    with refuses(ValueError, 'Unconfirmed Helm'):
        install('evals', releases=contradictory)
    assert helm('get', 'metadata', 'hydra-eval-a', '-o', 'json')['revision'] == 3
    assert helm('get', 'metadata', 'hydra-eval-b', '-o', 'json')['revision'] == rev == 2
    # Replace only the live PDB identity in the first post-write API response.
    writes = []

    def trace(*args, obj=None):
        result = helm(*args, obj=obj)
        if obj:
            writes.append(obj['component'])
        return result

    def replaced(*args, obj=None):
        result = progressing(*args, obj=obj)
        if writes and args[0] == 'get' and 'poddisruptionbudget' in args[1]:
            for item in result['items']:
                if item['kind'] == 'PodDisruptionBudget' and item['metadata']['name'] == 'scaler':
                    item['metadata']['uid'] = 'other'
        return result

    with refuses(ValueError, 'Unexpected replacement'):
        install('control', replaced, trace)
    assert writes == ['scaler']
    kube('delete', 'deployment', 'eval-a', '--wait=false')
    for phase in ('preflight', 'apply'):
        cli(phase, fleet['evals'], 'Missing deployment membership')
    assert 'eval-a' not in uids()

else:
    # A real HPA can request another replica before that replica is available.
    # Interrupt after the HPA activates, before starting the next service.
    events = []

    def stalled(*args, obj=None):
        if args[0] in ('rollout', 'wait'):
            events.append((args[0], args[2]))
            if len(events) == 3:
                raise TimeoutError('second rollout stalled')
        return progressing(*args, obj=obj)

    with refuses(TimeoutError, 'stalled'):
        install('foundation', client=stalled)
    assert events == [('rollout', 'deployment/highs'), ('wait', 'hpa/highs'), ('rollout', 'deployment/highs')]
    # The rollout status refers to the old UID, not the replacement.
    events.clear()
    revision = helm('get', 'metadata', 'hydra-highs-scale', '-o', 'json')['revision']

    def switched(*args, obj=None):
        result = progressing(*args, obj=obj)
        if args[0] == 'rollout':
            events.append(args[2])
        if events and args[:2] == ('get', 'deployments'):
            next(d for d in result['items'] if d['metadata']['name'] == 'highs')['metadata']['uid'] = 'other'
        return result

    with refuses(ValueError, 'Unexpected deployment identity'):
        install('foundation', client=switched)
    assert events == ['deployment/highs']
    assert helm('get', 'metadata', 'hydra-highs-scale', '-o', 'json')['revision'] == revision
    if 'staging-cache' in after:
        assert helm('get', 'metadata', 'hydra-staging-cache', '-o', 'json')['revision'] == 2
print(profile, 'interrupted release did not advance to next service')
