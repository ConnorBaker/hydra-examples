"""Serial Helm 4 service releases. One trusted installer per dedicated namespace.

Do not apply a previous fixed-size Deployment with spec.replicas removed:
three-way apply can reset it to the API default of one. Seed on CREATE only,
then patch only the Pod template on an existing HPA target. Evaluators are
create-only: changing an active listener can kill a charged producer.
"""

import base64
import json
import os
import re
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

LABEL = 'hydra.io/control-scaling'
PROFILE = 'cpu-v1'
NS = 'hydra-fleet'
CHART = 'hydra-grouped'
VERSION = '0.1.0'
NETWORK = {'ServiceAccount', 'Role', 'RoleBinding', 'NetworkPolicy', 'Service'}
KEEP = 'helm.sh/resource-policy'
LISTENERS = {'eval-a', 'eval-b'}
SERVICES = LISTENERS | {'scaler', 'staging-cache', 'highs', 'coordinator', 'gateway'}
COMPONENTS = SERVICES | {'network'} | {name + '-scale' for name in SERVICES - {'staging-cache', 'scaler'}}


def floor(name, limits):
    return 1 if name in LISTENERS and not limits else 2


def require(ok, message):
    if not ok:
        raise ValueError(message)


def external_staging(url, key):
    # The growth profile has no budget for the built-in cache. Do not
    # accept its short name, Kubernetes search suffixes, or URL aliases.
    error = 'Listener growth requires an independent HTTPS staging endpoint and a Nix public key'
    require(url.isascii() and all(32 < ord(c) < 127 for c in url), error)
    endpoint = urlsplit(url)
    host = (endpoint.hostname or '').rstrip('.')
    require(endpoint.scheme == 'https' and endpoint.username is None and not endpoint.query
            and not endpoint.fragment and (endpoint.port is None or endpoint.port > 0)
            and re.fullmatch(r'[a-z0-9.-]+(?::[0-9]+)?', endpoint.netloc.lower())
            and re.fullmatch(r'[a-zA-Z0-9_./~-]*', endpoint.path) and '.' in host
            and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in host.split('.'))
            and 'svc' not in host.split('.') and host != 'staging-cache.hydra-fleet', error)
    name, _, encoded = key.partition(':')
    require(re.fullmatch(r'[a-zA-Z0-9_.-]+', name) and re.fullmatch(r'[A-Za-z0-9+/]{43}=', encoded)
            and base64.b64encode(base64.b64decode(encoded, validate=True)).decode() == encoded, error)


def listing(kube, *args):
    # An empty page is not evidence that there are no competing writers.
    result = kube('get', *args, '-o', 'json')
    require(isinstance(result.get('items'), list) and result.get('metadata', {}).get('continue', '') == '',
            f'Incomplete {args[0]} listing')
    return result['items']


def objects(items, kind=None):
    if kind:
        require(all(obj['kind'] == kind for obj in items), f'Ambiguous {kind} inventory')
        result = {o['metadata']['name']: o for o in items}
    else:
        result = {(o['kind'], o['metadata']['name']): o for o in items}
    require(len(result) == len(items), f'Ambiguous {kind or "resource"} inventory')
    return result


def owned(obj):
    meta = obj['metadata']
    return meta.get('labels', {}).get(LABEL) == PROFILE and not meta.get('deletionTimestamp')


def check_hpa(name, obj, limits):
    spec = obj['spec']
    require(name in limits and owned(obj) and spec['scaleTargetRef'] == {
        'apiVersion': 'apps/v1', 'kind': 'Deployment', 'name': name,
    } and spec['minReplicas'] == 2 and spec['maxReplicas'] == limits[name],
            f'Unexpected autoscaler {name}; do not share this namespace or a scale target')
    if name in LISTENERS:
        # Validate the live as well as desired policy. A PDB alone cannot
        # prevent an HPA-driven replica decrease or a lower maxReplicas.
        require(spec.get('behavior', {}).get('scaleDown', {}).get('selectPolicy') == 'Disabled',
                f'Unsafe evaluator scale-down policy on {name}')


def uid(obj):
    value = obj['metadata'].get('uid')
    require(isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9-]+', value), 'Missing or invalid live UID')
    return value


def owner(obj, component):
    meta = obj['metadata']
    notes = meta.get('annotations', {})
    identity = (meta.get('labels', {}).get('app.kubernetes.io/managed-by'),
                notes.get('meta.helm.sh/release-name'), notes.get('meta.helm.sh/release-namespace'))
    expected = ('Helm', 'hydra-' + component, NS) if component else (None, None, None)
    require(identity == expected and meta['namespace'] == NS and not meta.get('deletionTimestamp'),
            f"Unexpected ownership of {obj['kind']}/{meta['name']}")


def inventory(kube, limits):
    # Check the *whole* dedicated namespace: even a differently named HPA
    # can compete for the same Deployment, including a worker or listener.
    deployments = objects(listing(kube, 'deployments'), 'Deployment')
    if LISTENERS & limits.keys():
        require('staging-cache' not in deployments, 'Listener growth requires external staging')
    hpas = objects(listing(kube, 'hpa'), 'HorizontalPodAutoscaler')
    for name, obj in hpas.items():
        check_hpa(name, obj, limits)
        require(name in deployments, f'Orphaned autoscaler {name}')
        owner(obj, name + '-scale')
        uid(obj)
    for name, dep in deployments.items():
        if not limits:
            require(LABEL not in dep['metadata'].get('labels', {}), 'Cannot revert an elastic fleet')
        if name in SERVICES:
            spec = dep['spec']
            minimum = floor(name, limits)
            fixed = name not in LISTENERS and name not in limits
            require((not limits or owned(dep)) and not dep['metadata'].get('deletionTimestamp') and
                    not spec.get('paused') and
                    ((fixed and not limits) or minimum <= spec['replicas'] <= limits.get(name, minimum)),
                    f'Unexpected ownership or scale for {name}; do not convert a running fleet')
            owner(dep, name if fixed else None)
            uid(dep)
    return deployments, hpas


def template_patch(name, live, want):
    spec, target = live['spec'], want['spec']
    require(spec['selector'] == target['selector'] and spec['strategy'] == target['strategy'] and
            spec.get('minReadySeconds', 0) == target.get('minReadySeconds', 0),
            f'Unexpected deployment policy for {name}')
    # A concurrent HPA scale changes resourceVersion, not UID. Do not
    # reassert the old replica count, even on the first interrupted install.
    return [{'op': 'test', 'path': '/metadata/uid', 'value': uid(live)},
            {'op': 'replace', 'path': '/spec/template', 'value': target['template']}]


def check_template(kube, name, live, want):
    # Compare after API defaulting. No live write on mismatch or agreement.
    patch = template_patch(name, live, want)
    preview = kube('patch', 'deployment', name, '--type=json', '-p', json.dumps(patch),
                   '--dry-run=server', '-o', 'json')
    require(preview['spec']['template'] == live['spec']['template'],
            f'Changing {name} requires separate fenced evaluator maintenance' if name in LISTENERS
            else f'Unexpected live template for {name}')


def by_kind(items, kind):
    return {name: obj for (k, name), obj in items.items() if k == kind}


def components(items, deps, live, limits):
    # The checked chart validates the complete role-specific object sets.
    # Never pass even an unused Secret or a worker to Helm: values persist.
    values = {name: {'component': name, 'resources': []} for name in deps}
    for name in values.keys() & (limits.keys() | LISTENERS):
        values[name]['externalScale'] = True
    for (kind, name), obj in items.items():
        if kind == 'Namespace':
            require(obj == {'apiVersion': 'v1', 'kind': kind, 'metadata': {'name': NS}}, 'Unexpected Namespace')
            continue
        owner(obj, None)
        require('uid' not in obj['metadata'], 'Unexpected rendered UID')
        if kind in NETWORK:
            component = 'network'
        elif kind == 'HorizontalPodAutoscaler':
            component = name + '-scale'
        else:
            component = name.rpartition('-')[0] if kind == 'ConfigMap' else name
            require(kind in {'Deployment', 'PodDisruptionBudget', 'Ingress', 'ConfigMap'} and component in deps,
                    f'Unexpected {kind} in service render')
            if kind == 'Deployment':
                if values[name].get('externalScale'):
                    continue
                if name in live:
                    obj = obj | {'metadata': obj['metadata'] | {'uid': uid(live[name])}}
        values.setdefault(component, {'component': component, 'resources': []})['resources'].append(obj)
    require(values and all(v['resources'] for v in values.values()), 'Empty service release')
    return values


def history(helm, name, revision):
    # Helm 4 list hides some states and history --max 0 returns []. One
    # more than the expected latest number exposes duplicates as well.
    rows = helm('history', name, '--max', str(revision + 1), '-o', 'json')
    if not revision:
        require(rows is None, f'Unexpected Helm history for {name}')
        return
    # Upgrades retain ten revisions by default. Reject holes or a second
    # active/failed/pending revision even if status shows a healthy latest.
    message = f'Unconfirmed Helm history for {name}'
    require(isinstance(rows, list) and min(10, revision) <= len(rows) <= revision, message)
    for number, row in enumerate(rows, revision - len(rows) + 1):
        require(type(row['revision']) is int and row['revision'] == number and
                row['chart'] == f'{CHART}-{VERSION}' and
                row['status'] == ('deployed' if number == revision else 'superseded'), message)


def manifest(config, message):
    expected = objects(config['resources'])
    for key, obj in expected.items():
        owner(obj, None)
        if key[0] == 'ConfigMap':
            require(key[1].rpartition('-')[0] == config['component'] and obj.get('immutable') is True, message)
            expected[key] = obj | {'metadata': obj['metadata'] | {'annotations': {KEEP: 'keep'}}}
    return expected


def recorded(helm, values, revision, *, after=False):
    component = values['component']
    name = 'hydra-' + component
    message = f'Unconfirmed Helm release {name} revision {revision}; stop and reconcile'
    history(helm, name, revision)
    if not revision:
        return {}  # history confirmed absence
    meta = helm('get', 'metadata', name, '-o', 'json')
    require(meta['name'] == name and meta['namespace'] == NS and meta['chart'] == CHART and
            meta['version'] == VERSION and meta['status'] == 'deployed' and
            type(meta['revision']) is int and meta['revision'] == revision, message)
    status = helm('status', name, '-o', 'json')
    config = status['config']
    require(status['name'] == name and status['namespace'] == NS and status['apply_method'] == 'ssa' and
            type(status['version']) is int and status['version'] == revision and
            status['info']['status'] == 'deployed' and config['component'] == component and
            config.get('externalScale') == values.get('externalScale') and (not after or config == values), message)
    # The chart emits exactly one compact JSON object per document. Check
    # the *stored manifest* too: Helm deletes omitted objects on upgrade.
    docs = objects([json.loads(line) for line in status['manifest'].split('\n')
                    if line and line != '---' and not line.startswith('# Source: ')])
    require(docs == manifest(config, message) and docs, message)
    return docs


def mounted_config(dep, role):
    volumes = dep['spec']['template']['spec']['volumes']
    volume, = [v for v in volumes if v['name'] == role]
    source = volume['projected']['sources'][0] if role == 'scaler' else volume
    return source['configMap']['name']


def worker_pins(live, message):
    checkpoint = Path(os.environ['HYDRA_RECORD']).with_name('worker-deployments.json')
    require(not checkpoint.is_symlink() and checkpoint.is_file(), message)
    pins = json.loads(checkpoint.read_text())
    actual = {name: uid(dep) for name, dep in live.items()
              if dep['metadata'].get('labels', {}).get('hydra.io/autoscale') == 'true'}
    require(pins == actual and len(pins) >= 2 and len(set(pins.values())) == len(pins), message)
    return pins


def scaler_binding(docs, *, repair=False):
    name = mounted_config(docs['Deployment', 'scaler'], 'scaler')
    config = json.loads(docs['ConfigMap', name]['data']['scaler.json'])
    if not repair:
        return config
    for setting in ('intervalMs', 'graceMs', 'electionQuietMs', 'parallelism'):
        config.pop(setting, None)
    for worker in config['workers']:
        worker.pop('baseline', None)
    return config


def scaler_repair(previous, desired, live):
    # The shell checked this original checkpoint against the receipt and
    # rendered the new scaler from the verified worker UIDs. Recheck them
    # against both the lost scaler's retained projection and this inventory.
    message = 'Lost scaler requires original worker pins and matching release configuration'
    pins = worker_pins(live, message)
    original = scaler_binding(previous, repair=True)
    workers = original['workers']
    require(len(workers) == len(pins) and {w['name']: w['uid'] for w in workers} == pins and
            original == scaler_binding(desired, repair=True) and
            all(live[w['name']]['metadata']['labels']['hydra.io/claimant'] == w['claimant'] for w in workers), message)


def check_config(obj, want, message, *, helm=True):
    require((not helm or obj['metadata']['annotations'].get(KEEP) == 'keep') and obj.get('immutable') is True and
            obj['data'] == want['data'] and not obj.get('binaryData'), message)


def observed(kube, component, desired, previous, *, repair=None, after=False):
    # Require the old set and its owner. Only content-addressed ConfigMaps
    # may disappear from a manifest; their live keep annotation is critical.
    require(all(kind == 'ConfigMap' for kind, _ in previous.keys() - desired.keys()) and
            (not previous or all(kind != 'Deployment' for kind, _ in desired.keys() - previous.keys())),
            f'Refusing ownership changes in hydra-{component}')
    keys = previous.keys() | desired.keys()
    kinds = ','.join(sorted({kind.lower() for kind, _ in keys}))
    current = objects(listing(kube, kinds))
    for key in keys:
        kind, name = key
        message = f'Unexpected release membership or contents for {kind}/{name}'
        if key not in current:
            require(key not in previous or key == repair, message)
            continue
        require(key != repair, message)
        if key not in previous:
            require(previous and kind == 'ConfigMap', message)  # retained from this same release
        obj = current[key]
        owner(obj, component)
        identity = uid(obj)
        if kind == 'Deployment' and not after:
            require(desired[key]['metadata'].get('uid') == identity, message)
        for resource in (previous.get(key), desired.get(key)):
            if resource:
                require(resource['metadata'].get('uid', identity) == identity and
                        resource['apiVersion'] == obj['apiVersion'], message)
                if kind == 'ConfigMap':
                    check_config(obj, resource, message)
    return {key: current[key] for key in keys if key in current}


def release_revisions(helm, live, hpas, limits):
    # List includes pending and uninstalled releases, but Helm 4.3.2 can
    # omit an unknown/deleted status. Check history by name independently.
    rows = helm('list', '--max', '0', '-o', 'json')
    require(isinstance(rows, list), 'Incomplete Helm listing')
    revisions = {}
    scales = {name + '-scale' for name in hpas}
    targets = {name + '-scale' for name in limits.keys() & live.keys()}
    allowed = {'hydra-' + component for component in SERVICES | {'network'} | targets}
    for row in rows:
        name = row['name']
        require(name in allowed and name not in revisions and
                row['namespace'] == NS and row['status'] == 'deployed' and
                row['chart'] == f'{CHART}-{VERSION}' and re.fullmatch(r'[1-9][0-9]*', row['revision']),
                f'Unexpected or incomplete Helm release {name}')
        revisions[name] = int(row['revision'])
    for component in (SERVICES & live.keys()) | scales:
        require('hydra-' + component in revisions, f'Missing Helm release for {component}')
    return revisions


def releases(kube, helm, values, live, hpas, limits, preflight):
    revisions = release_revisions(helm, live, hpas, limits)
    if preflight:
        for component in sorted(COMPONENTS - values.keys()):
            name = 'hydra-' + component
            history(helm, name, revisions.get(name, 0))
    previous, before = {}, {}
    for component, config in values.items():
        revision = revisions.get('hydra-' + component, 0)
        repair = None
        desired = objects(config['resources'])
        docs = previous[component] = recorded(helm, config, revision)
        if docs and component in SERVICES and component not in live:
            require(component == 'scaler', f'Missing deployment membership for {component}')
            scaler_repair(docs, desired, live)
            repair = ('Deployment', 'scaler')
        elif docs and component.endswith('-scale'):
            target = component.removesuffix('-scale')
            key = ('HorizontalPodAutoscaler', target)
            check_hpa(target, docs[key], limits)
            if target not in hpas:
                repair = key
        before[component] = observed(kube, component, desired, docs, repair=repair)

    def release(component):
        name = 'hydra-' + component
        config = values[component]
        revision = revisions.get(name, 0)
        command = ['upgrade' if revision else 'install', name, os.environ['HYDRA_GROUPED_CHART']]
        if revision:
            command.append('--reset-values')
        helm(*command, '--server-side=true', '--no-hooks', '--wait=hookOnly', '--timeout=600s', '--values', '-',
             obj=config)
        docs = recorded(helm, config, revision + 1, after=True)
        current = observed(kube, component, docs, previous[component] | docs, after=True)
        require(all(uid(current[key]) == uid(obj) for key, obj in before[component].items()),
                f'Unexpected replacement of an object in {name}')
        return current

    return release


def rollout(kube, dep, identity, limits, autoscaler=None):
    name = dep['metadata']['name']
    kube('rollout', 'status', f'deployment/{name}', '--timeout=600s')
    deployments, hpas = inventory(kube, limits)
    deployed = deployments[name]
    require(uid(deployed) == identity and (name in limits or deployed['spec']['replicas'] == dep['spec']['replicas']),
            f'Unexpected deployment identity or scale for {name}')
    if autoscaler:
        require(uid(hpas[name]) == uid(autoscaler), f'Unexpected replacement of HPA {name}')
    check_template(kube, name, deployed, dep)


def install(kube, bundle, limits, preflight, helm):
    live, autoscalers = inventory(kube, limits)

    items = objects(bundle['items'])
    deps = by_kind(items, 'Deployment')
    hpas = by_kind(items, 'HorizontalPodAutoscaler')
    if LISTENERS & limits.keys():
        require('staging-cache' not in deps, 'Listener growth requires external staging')
    require(hpas.keys() == deps.keys() & limits.keys(), 'Missing or extra autoscaler')
    if preflight:
        require(deps.keys() == LISTENERS, 'Expected both evaluator deployments')
    patches = {}
    for name, dep in deps.items():
        require(name in SERVICES and (not limits or owned(dep)), f'Not a service: {name}')
        if name in limits:
            check_hpa(name, hpas[name], limits)
            require('replicas' not in dep['spec'], f'Conflicting scale owner for {name}')
        else:
            require(dep['spec']['replicas'] == floor(name, limits), f'Wrong fixed replica count for {name}')
        if name in LISTENERS and name not in live:
            # A replacement Deployment could adopt an orphaned ReplicaSet
            # and have Recreate terminate its producers to install this one.
            matching = listing(kube, 'replicasets,pods', '-l', f'app.kubernetes.io/name={name}')
            require(not matching, f'Refusing to adopt orphaned resources for {name}')
        if name in live:
            if name in LISTENERS:
                check_template(kube, name, live[name], dep)
            else:
                patches[name] = template_patch(name, live[name], dep)
    values = components(items, deps, live, limits)
    release = releases(kube, helm, values, live, autoscalers, limits, preflight)
    if preflight:
        return
    if 'network' in values:
        release('network')
    for name, dep in deps.items():
        external = values[name].get('externalScale')
        if not external and name in live and live[name]['spec']['replicas'] != 2:
            # Correct only fixed drift, without forcing Helm SSA conflicts.
            scale = [patches[name][0],
                     {'op': 'test', 'path': '/spec/replicas', 'value': live[name]['spec']['replicas']},
                     {'op': 'replace', 'path': '/spec/replicas', 'value': 2}]
            kube('patch', 'deployment', name, '--type=json', '-p', json.dumps(scale))
        current = release(name)
        if external:
            if name not in live:
                spec = dict(dep['spec'], replicas=floor(name, limits))
                live[name] = kube('create', '-f', '-', '-o', 'json', obj={**dep, 'spec': spec})
            elif name in patches:
                kube('patch', 'deployment', name, '--type=json', '-p', json.dumps(patches[name]))
        else:
            live[name] = current['Deployment', name]
        identity = uid(live[name])
        rollout(kube, dep, identity, limits)
        if name in limits:
            current = release(name + '-scale')
            autoscaler = current['HorizontalPodAutoscaler', name]
            check_hpa(name, autoscaler, limits)
            kube('wait', '--for=condition=ScalingActive', f'hpa/{name}', '--timeout=300s')
            # The HPA can already have requested more replicas than are ready.
            rollout(kube, dep, identity, limits, autoscaler)


def worker_template(live, want):
    # The scaler retains its marker even at zero replicas. Preserve it on
    # cold template updates and in the read-only smoke comparison.
    owner(live, None)
    meta = live['metadata']
    require(type(meta.get('generation')) is int and meta['generation'] > 0, 'Missing worker generation')
    require(meta['name'] == want['metadata']['name'] and
            all(want['metadata'][field].items() <= meta[field].items() for field in ('annotations', 'labels')),
            f"Unexpected worker identity for {meta['name']}")
    labels = meta['labels']
    marker = labels.get('hydra.io/activation')
    require(marker == live['spec']['template']['metadata']['labels'].get('hydra.io/activation') and
            (marker is not None) == labels.get('hydra.io/scale-revision', '').startswith('active-') and
            (marker is None or (re.fullmatch(r'active-[1-9][0-9]*', marker) and
                                int(marker[7:]) < meta['generation'])), 'Inconsistent Hydra activation labels')
    if marker is not None:
        want = deepcopy(want)
        want['spec']['template']['metadata']['labels']['hydra.io/activation'] = marker
    return want


def verify_workers(wanted, deps, live, services):
    record = Path(os.environ['HYDRA_RECORD'])
    require(record.is_file() and not record.is_symlink(), 'Missing installation record or worker pins')
    saved = json.loads(record.read_text())
    pins = worker_pins(live, 'Missing or changed worker Deployment UIDs or worker pins')
    require(type(saved['version']) is int and saved['version'] == 2 and not SERVICES.intersection(pins) and
            deps.keys() == services | pins.keys(), 'Unexpected workload inventory')
    queue = saved['receipt_a']['managedWarmQueue']
    scaler = scaler_binding(wanted)
    workers = [{'name': row['id'], 'uid': pins[row['id']], 'claimant': row['claimant'],
                'baseline': deps[row['id']]['spec']['replicas'] == 1} for row in queue['rule']['placements']]
    require(len(workers) == len(pins) and {w['name'] for w in workers} == pins.keys() and
            scaler['workers'] == workers and scaler['wireHistory'] == queue['wireHistory'] and
            scaler['history'] == queue['destination']['ledgerHistory'] and scaler['scope'] == queue['scope'],
            'Scaler does not match the original worker bindings')
    return pins


def role_bindings(dep):
    # A mutating admission hook also runs on our dry-run patch. Compare
    # executable roles and their actual credential/configuration sources
    # directly, ignoring only API defaults for these fields.
    pod = dep['spec']['template']['spec']
    volumes = [(v['name'], source, {'defaultMode': 420, **v[source]}) for v in pod.get('volumes', [])
               for source in ('configMap', 'secret', 'projected') if source in v]
    containers = [(role, c['name'], c['image'], c.get('command'), c.get('args'), c.get('env', []),
                   [{'readOnly': False, **m} for m in c.get('volumeMounts', [])])
                  for role in ('containers', 'initContainers') for c in pod.get(role, [])]
    return pod.get('serviceAccountName', 'default'), volumes, containers


def verify_routes(kube, wanted, live, deps):
    # kubectl exec also selects by labels; neither coordinator nor scaler
    # has a Service to expose a competing Deployment in the usual check.
    network = objects(listing(kube, 'service,serviceaccount'))
    routes = by_kind(network, 'Service')
    # Helm stores the intended account. Also check its live provider binding.
    for name, account in by_kind(wanted, 'ServiceAccount').items():
        current = network['ServiceAccount', name]
        owner(current, 'network')
        annotations = current['metadata']['annotations']
        identities = {k: v for k, v in annotations.items() if not k.startswith('meta.helm.sh/')}
        require(identities == account['metadata'].get('annotations', {}), f'Changed service account: {name}')
    for name, dep in deps.items():
        selector = dep['spec']['selector']['matchLabels']
        selected = {n for n, d in live.items()
                    if selector.items() <= d['spec']['template']['metadata']['labels'].items()}
        require(selected == {name}, f'Ambiguous Deployment selector for {name}')
        if name in ('scaler', 'coordinator'):
            continue
        owner(routes[name], 'network')
        actual, expected = routes[name]['spec'], wanted['Service', name]['spec']
        require(actual.get('type', 'ClusterIP') == 'ClusterIP' and actual['selector'] == expected['selector'] == selector
                and [{'protocol': 'TCP', **p} for p in actual['ports']] ==
                [{'protocol': 'TCP', **p} for p in expected['ports']], f'Unexpected service routing for {name}')


def verify(kube, bundle, limits, helm):
    # One trusted render from the original evidence, NOT a plan for a new
    # install. No missing resource is repairable on the way to submission.
    require(bundle['kind'] == 'List' and isinstance(bundle['items'], list), 'Expected one workload List')
    wanted = objects(bundle['items'])
    deps = by_kind(wanted, 'Deployment')
    services = SERVICES if 'staging-cache' in deps else SERVICES - {'staging-cache'}
    live, hpas = inventory(kube, limits)
    pins = verify_workers(wanted, deps, live, services)
    scaled = by_kind(wanted, 'HorizontalPodAutoscaler')
    require(deps.keys() <= live.keys() and scaled.keys() == services & hpas.keys() == services & limits.keys(),
            'Missing Deployment or autoscaler')
    configs = objects(listing(kube, 'configmaps'), 'ConfigMap')
    verify_routes(kube, wanted, live, deps)
    for name, hpa in scaled.items():
        require(hpas[name]['spec']['metrics'] == hpa['spec']['metrics'],
                f'Unexpected autoscaling metrics for {name}')
    for name, dep in deps.items():
        if name not in ('highs', 'staging-cache'):
            role = 'worker' if name in pins else 'scaler' if name == 'scaler' else 'config'
            ref = mounted_config(dep, role)
            key = ('ConfigMap', ref)
            require(key in wanted and wanted[key].get('immutable') is True and ref in configs and
                    ref.rpartition('-')[0] == name, f'Missing or misbound ConfigMap for {name}')
            cm = configs[ref]
            owner(cm, name if name in services else None)
            uid(cm)
            check_config(cm, wanted[key], f'Unexpected live ConfigMap/{ref}', helm=name in services)
            if name in pins:
                # Exclude both installer-owned objects from Helm membership.
                del wanted[key], wanted['Deployment', name]

        current = live[name]
        spec, status = current['spec'], current['status']
        count = spec['replicas']
        require(not spec.get('paused') and (name in limits or count == dep['spec']['replicas']) and
                status.get('observedGeneration') == current['metadata']['generation'] > 0 and
                not status.get('unavailableReplicas') and not status.get('terminatingReplicas') and
                all(status.get(field, 0) == count for field in
                    ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas')),
                f'Stale or unexpected Deployment scale for {name}')
        require(role_bindings(current) == role_bindings(dep), f'Unexpected image roles or mounts for {name}')
        check_template(kube, name, current, worker_template(current, dep) if name in pins else dep)

    revisions = release_revisions(helm, live, hpas, limits)
    values = components(wanted, sorted(services), live, limits)
    for component, config in values.items():
        docs = recorded(helm, config, revisions['hydra-' + component])
        message = f'Unexpected recorded manifest for hydra-{component}'
        expected = manifest(config, message)
        # Only upgrades carry the pre-existing Deployment UID in the chart.
        key = ('Deployment', component)
        if key in expected and key in docs and 'uid' not in docs[key]['metadata']:
            del expected[key]['metadata']['uid']
        require(docs == expected, message)


def clients(command):
    def kube(*args, obj=None):
        read = args[-2:] == ('-o', 'json')
        response = subprocess.run(command + list(args), text=True, check=True,
                                  input=json.dumps(obj) if obj is not None else None,
                                  stdout=subprocess.PIPE if read else None)
        if read:
            return json.loads(response.stdout)

    if command == ['k3s', 'kubectl', '-n', NS]:
        require(os.environ.get('KUBECONFIG') == '/etc/rancher/k3s/k3s.yaml', 'Missing K3s kubeconfig')
        context = []
    else:
        require(len(command) == 5 and command[:2] == ['kubectl', '--context'] and command[2] and
                command[3:] == ['-n', NS], 'Unexpected Kubernetes context')
        context = ['--kube-context', command[2]]
    require(not any(key.startswith('HELM_KUBE') for key in os.environ), 'Unexpected Helm Kubernetes override')

    def helm(*args, obj=None):
        require(Path(os.environ['HYDRA_GROUPED_CHART']).is_absolute(), 'Expected grouped chart path')
        # Neither manifests nor diagnostics containing values go to the terminal.
        try:
            response = subprocess.run(['helm', *context, '-n', NS, *args], env=dict(os.environ, HELM_DRIVER='secret'),
                                      input=json.dumps(obj) if obj is not None else None,
                                      text=True, check=True, capture_output=True)
        except subprocess.CalledProcessError as error:
            if (args[0] == 'history' and error.returncode == 1 and error.stdout == '' and
                    error.stderr == 'Error: release: not found\n'):
                return None
            raise
        if obj is None:
            result = json.loads(response.stdout)
            require(result is not None, 'Incomplete Helm response')
            return result

    return kube, helm


def main():
    action, budget, *command = sys.argv[1:]
    if action == 'worker-patch':
        live, want = json.load(sys.stdin)
        template = worker_template(live, want)['spec']['template']
        version = live['metadata']['resourceVersion']
        require(isinstance(version, str) and version, 'Missing worker resourceVersion')
        return json.dump([{'op': 'test', 'path': '/metadata/resourceVersion', 'value': version},
                          {'op': 'replace', 'path': '/spec/template', 'value': template}], sys.stdout)
    if action == 'check-staging':
        return external_staging(os.environ['HYDRA_STAGING_URL'], os.environ['HYDRA_STAGING_PUB'])
    require(action in ('preflight', 'apply', 'unstarted', 'verify'), 'Unexpected control install phase')

    kube, helm = clients(command)
    if action == 'unstarted':
        require(helm('list', '--max', '0', '-o', 'json') == [], 'Expected no Helm releases before staging')
        # Also catch unknown/legacy statuses masked by `helm list`, even
        # for foreign names. Server-side filter for Helm's storage type
        # only, not application Secrets; never infer absence on API failure.
        require(not listing(kube, 'secrets', '--field-selector=type=helm.sh/release.v1'),
                'Unexpected Helm history before staging')
        return

    settings = json.loads(os.environ['HYDRA_CONTROL'])
    resources = json.loads(Path(budget).read_text())
    limits = {} if settings['control_cpu_targets'] is None else resources['maxReplicas']
    if settings.get('listener_cpu_targets') is not None:
        require(limits and settings['listener_cpu_targets'].keys() == LISTENERS,
                'Listener growth requires elastic controls and both pools')
        limits = limits | resources['listenerMax']

    bundle = json.load(sys.stdin)
    if action == 'verify':
        return verify(kube, bundle, limits, helm)
    install(kube, bundle, limits, action == 'preflight', helm)


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f'Control installation stopped: {error.cmd[0]} exited {error.returncode}; check release and live state')
    except (KeyError, ValueError, TypeError, IndexError) as error:
        sys.exit(f'Control installation stopped: {error}')
