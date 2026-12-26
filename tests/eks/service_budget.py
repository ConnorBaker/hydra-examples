"""Measure requests, not usage or EKS add-on overhead."""

import json

from k3s_cluster import Cluster


def service_quantity(row):
    """Canonical API quantities used here, in millicores and bytes."""
    cpu, memory = row.get('cpu', '0'), row.get('memory', '0')
    scale = {'Ki': 1024, 'Mi': 1024**2, 'Gi': 1024**3, 'k': 1000, 'M': 1000**2, 'G': 1000**3}
    suffix = memory[-2:] if memory.endswith('i') else memory[-1:]
    return (int(cpu[:-1]) if cpu.endswith('m') else int(cpu) * 1000,
            int(memory[:-len(suffix)]) * scale[suffix] if suffix in scale else int(memory))


def pod_request(pod):
    # No restartable init containers, RuntimeClass overhead or Pod-level
    # requests in this fixture. Fail if the scheduling model changes.
    assert not pod['other'], pod
    app = [service_quantity(r) for r in pod['app']]
    init = [service_quantity(r) for r in pod['init']]
    return tuple(max([sum(r[i] for r in app)] + [r[i] for r in init]) for i in (0, 1))


def service_snapshot(cluster: Cluster):
    # Do not copy the full PodList (particularly the environment) into logs.
    pods = json.loads(cluster.kube1.succeed('''set -o pipefail
      k3s kubectl get pods -A -o json | jq -ce '[.items[]
        | select(.spec.nodeName == "kube1" or .spec.nodeName == "kube2")
        | select(.status.phase != "Succeeded" and .status.phase != "Failed")
        | {ns: .metadata.namespace, name: .metadata.name, uid: .metadata.uid,
           role: .metadata.labels["app.kubernetes.io/name"], node: .spec.nodeName,
           ready: (.metadata.deletionTimestamp == null and any(.status.conditions[]?; .type == "Ready" and .status == "True")),
           app: [.spec.containers[] | (.resources.requests // {})],
           init: [.spec.initContainers[]? | (.resources.requests // {})],
           other: ((.spec.overhead | length > 0) or (.spec.resources | length > 0) or any(.spec.initContainers[]?; .restartPolicy))}]' ''').strip())
    roles = {'eval-a', 'eval-b', 'highs', 'coordinator', 'gateway', 'scaler'}
    if not cluster.external_staging:
        roles.add('staging-cache')
    services = [pod for pod in pods if pod['ns'] == cluster.namespace and pod['role'] in roles]
    platform = [pod for pod in pods if pod not in services and pod['node'] == 'kube1']
    ready = [pod for pod in services if pod['ready']]
    placement = {role: sorted(p['node'] for p in ready if p['role'] == role) for role in sorted(roles)}
    assert all(len(nodes) == (1 if name.startswith('eval-') else 2) for name, nodes in placement.items()), placement
    print('Ready service placement:', placement, flush=True)
    return ready, platform


def submission_budget(cluster: Cluster, budget):
    nodes = json.loads(cluster.kube1.succeed('''set -o pipefail
      k3s kubectl get node kube1 kube2 -o json | jq -ce '[.items[] |
        {name: .metadata.name, zone: .metadata.labels["topology.kubernetes.io/zone"], alloc: .status.allocatable}]' '''))
    assert {n['name']: n['zone'] for n in nodes} == {'kube1': 'az-a', 'kube2': 'az-b'}, nodes
    services, platform = service_snapshot(cluster)
    # A successful evaluation in *each* lane follows. Require the removal to
    # take away a real evaluator, not just capacity that happened to be idle.
    assert {p['node'] for p in services if p['role'].startswith('eval-')} == {'kube1', 'kube2'}, services
    initial = {p['uid'] for p in services if p['node'] == 'kube2' and p['role'].startswith('eval-')}
    spec, reserve = budget['node'], budget['reserve']
    limit = (spec['vcpus'] * 1000 - reserve['cpuMillis'], (spec['memoryMiB'] - reserve['memoryMiB']) * 2**20)
    alloc = service_quantity(next(n['alloc'] for n in nodes if n['name'] == 'kube1'))
    extra = []
    for i in (0, 1):
        base = sum(pod_request(p)[i] for p in services)
        surge = max(pod_request(p)[i] for p in services if not p['role'].startswith('eval-'))
        others = sum(pod_request(p)[i] for p in platform)
        # Reserve only what's missing: avoid double-charging kubelet and
        # actual platform Pods. The existing submitter stays until test end.
        pad = alloc[i] - others - limit[i]
        assert base + surge <= limit[i] and pad >= 0, (base, surge, others, pad, limit, alloc)
        extra.append(pad)
        print(('millicores', 'bytes')[i], 'alloc/platform/submitter/services/surge:', alloc[i], others, pad, base, surge)
    return initial, alloc, limit, {'cpu': f'{extra[0]}m', 'memory': str(extra[1])}


def check_survivor(cluster: Cluster, initial, alloc, limit):
    services, platform = service_snapshot(cluster)
    assert all(p['node'] == 'kube1' and p['uid'] not in initial for p in services), services
    assert any(p['ns'] == cluster.namespace and p['name'] == 'submitter' and p['ready'] for p in platform), platform
    for i in (0, 1):
        free = alloc[i] - sum(pod_request(p)[i] for p in platform)
        assert sum(pod_request(p)[i] for p in services) <= free <= limit[i], (free, limit, platform)


def healthy_clients(items, names):
    # A clean restart count on one replica cannot mask a crashing peer.
    identities = set()
    for pod in items:
        if pod['metadata'].get('deletionTimestamp'):
            continue
        identities.add(pod['metadata']['uid'])
        status = pod['status']['containerStatuses']
        assert len(status) == len(names) and {c['name'] for c in status} == names
        for c in status:
            assert c['ready'] and c['restartCount'] == 0, (pod['metadata']['name'], c['name'], c['restartCount'])
    assert len(identities) == 2, (names, identities)
    return identities


def check_clients(cluster: Cluster, previous=None):
    roles = {'scaler': {'scaler'}, 'coordinator': {'observer', 'scheduler', 'reconciler-a', 'reconciler-b'}}
    snapshot = {}
    for role, names in roles.items():
        items = json.loads(cluster.kube1.succeed(f'{cluster.k} get pods -l app.kubernetes.io/name={role} -o json'))['items']
        snapshot[role] = healthy_clients(items, names)
    assert previous is None or previous == snapshot, (previous, snapshot)
    print('Ready with zero restarts: both scalers and both coordinators', snapshot, flush=True)
    return snapshot
