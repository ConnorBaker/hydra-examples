"""Install fixed or elastic service Deployments. One trusted installer per namespace.

Do not apply a previous fixed-size Deployment with spec.replicas removed:
three-way apply can reset it to the API default of one. Seed on CREATE only,
then patch only the Pod template on an existing HPA target. Evaluators are
create-only: changing an active listener can kill a charged producer.
"""

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit


LABEL = 'hydra.io/control-scaling'
PROFILE = 'cpu-v1'
LISTENERS = {'eval-a', 'eval-b'}
SERVICES = LISTENERS | {'scaler', 'staging-cache', 'highs', 'coordinator', 'gateway'}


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


def indexed(items, kind):
    result = {obj['metadata']['name']: obj for obj in items}
    require(len(items) == len(result) and all(obj['kind'] == kind for obj in items), f'Ambiguous {kind} inventory')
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


def inventory(kube, limits):
    # Check the *whole* dedicated namespace: even a differently named HPA
    # can compete for the same Deployment, including a worker or listener.
    deployments = indexed(listing(kube, 'deployments'), 'Deployment')
    if LISTENERS & limits.keys():
        require('staging-cache' not in deployments, 'Listener growth requires external staging')
    for name, obj in indexed(listing(kube, 'hpa'), 'HorizontalPodAutoscaler').items():
        check_hpa(name, obj, limits)
        require(name in deployments, f'Orphaned autoscaler {name}')
    for name, dep in deployments.items():
        if not limits:
            require(LABEL not in dep['metadata'].get('labels', {}), 'Cannot revert an elastic fleet')
        if name in SERVICES:
            spec = dep['spec']
            minimum = floor(name, limits)
            repairable = not limits and name not in LISTENERS
            require((not limits or owned(dep)) and not dep['metadata'].get('deletionTimestamp') and
                    not spec.get('paused') and
                    (repairable or minimum <= spec['replicas'] <= limits.get(name, minimum)),
                    f'Unexpected ownership or scale for {name}; do not convert a running fleet')
    return deployments


def template_patch(name, live, want, limits):
    spec, target = live['spec'], want['spec']
    require(spec['selector'] == target['selector'] and spec['strategy'] == target['strategy'] and
            spec.get('minReadySeconds', 0) == target.get('minReadySeconds', 0),
            f'Unexpected deployment policy for {name}')
    # A concurrent HPA scale changes resourceVersion, not UID. Do not
    # reassert the old replica count, even on the first interrupted install.
    patch = [{'op': 'test', 'path': '/metadata/uid', 'value': live['metadata']['uid']},
             {'op': 'replace', 'path': '/spec/template', 'value': target['template']}]
    if not limits and name not in LISTENERS and spec['replicas'] != target['replicas']:
        patch.extend([{'op': 'test', 'path': '/spec/replicas', 'value': spec['replicas']},
                      {'op': 'replace', 'path': '/spec/replicas', 'value': target['replicas']}])
    return json.dumps(patch)


def install(kube, bundle, limits, preflight):
    live = inventory(kube, limits)

    items = bundle['items']
    deps = indexed([d for d in items if d['kind'] == 'Deployment'], 'Deployment')
    hpas = indexed([h for h in items if h['kind'] == 'HorizontalPodAutoscaler'], 'HorizontalPodAutoscaler')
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
            patch = template_patch(name, live[name], dep, limits)
            if name in LISTENERS:
                # Compare after API defaulting. No live write on either
                # mismatch or agreement, including during reinstallation.
                preview = kube('patch', 'deployment', name, '--type=json', '-p', patch,
                               '--dry-run=server', '-o', 'json')
                require(preview['spec']['template'] == live[name]['spec']['template'],
                        f'Changing {name} requires separate fenced evaluator maintenance')
            else:
                patches[name] = patch
    if preflight:
        return

    other = [o for o in items if o['kind'] not in {'Deployment', 'HorizontalPodAutoscaler'}]
    if other:
        kube('apply', '-f', '-', obj={**bundle, 'items': other})
    for name, dep in deps.items():
        if name not in live:
            spec = dict(dep['spec'], replicas=floor(name, limits))
            kube('create', '-f', '-', obj={**dep, 'spec': spec})
        elif name in patches:
            kube('patch', 'deployment', name, '--type=json', '-p', patches[name])
        rollout = ('rollout', 'status', f'deployment/{name}', '--timeout=600s')
        kube(*rollout)
        if name in limits:
            kube('apply', '-f', '-', obj=hpas[name])
            kube('wait', '--for=condition=ScalingActive', f'hpa/{name}', '--timeout=300s')
            # The HPA can already have requested more replicas than are ready.
            kube(*rollout)


def main():
    action, budget, *command = sys.argv[1:]
    if action == 'check-staging':
        return external_staging(os.environ['HYDRA_STAGING_URL'], os.environ['HYDRA_STAGING_PUB'])
    require(action in ('preflight', 'apply'), 'Unexpected control install phase')
    settings = json.loads(os.environ['HYDRA_CONTROL'])
    resources = json.loads(Path(budget).read_text())
    limits = {} if settings['control_cpu_targets'] is None else resources['maxReplicas']
    if settings.get('listener_cpu_targets') is not None:
        require(limits and settings['listener_cpu_targets'].keys() == LISTENERS,
                'Listener growth requires elastic controls and both pools')
        limits = limits | resources['listenerMax']

    def kube(*args, obj=None):
        read = args[-2:] == ('-o', 'json')
        response = subprocess.run(command + list(args), text=True, check=True,
                                  input=json.dumps(obj) if obj is not None else None,
                                  stdout=subprocess.PIPE if read else None)
        if read:
            return json.loads(response.stdout)

    install(kube, json.load(sys.stdin), limits, action == 'preflight')


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f'Control installation stopped: {error}')
