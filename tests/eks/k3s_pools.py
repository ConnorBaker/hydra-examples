"""Stock demo on the four cold slots, with service evacuation between submissions."""

from collections import Counter
from datetime import timedelta
import json

from rescue import settled_fleet
from runner import DemoRun
from settlement import ObservedGrant

from build_process import live_container
from k3s_burst import worker_state
from k3s_cluster import PINNED_UIDS, RECEIPTS
from k3s_controls import ready_services
from k3s_load import BuildEvidence, WORKERS_LABEL, held_slots, objects, running_builds
from k3s_services import FixedFleet
from service_budget import check_clients, check_survivor


BUILDER = 'hydra.io/builder'


def cold_inventory(deployments, uids, slots, pool_for):
    assert len(deployments) == len(set(uids.values())) == 4
    assert {d['metadata']['name'] for d in deployments} == uids.keys() == slots.keys() == pool_for.keys()
    # This is the example's roster, independent of the renderer. The mapper
    # and generated node selectors could otherwise agree on a crossed pool.
    assert {n: (pool_for[n], s['claimant'], s['operation']) for n, s in slots.items()} == {
        'worker-steady-1': ('steady', '1101', '1000101'),
        'worker-steady-2': ('steady', '1102', '1000102'),
        'worker-burst-1': ('burst', '1201', '1000201'),
        'worker-burst-2': ('burst', '1202', '1000202'),
    }
    for dep in deployments:
        meta, spec = dep['metadata'], dep['spec']
        name = meta['name']
        assert meta['uid'] == uids[name] and not meta.get('deletionTimestamp') and spec['replicas'] == 0
        for labels in (meta['labels'], spec['selector']['matchLabels'], spec['template']['metadata']['labels']):
            assert labels['hydra.io/autoscale'] == 'true'
            assert labels['hydra.io/worker'] == name and labels['hydra.io/claimant'] == slots[name]['claimant']
        assert spec['template']['spec']['nodeSelector'][BUILDER] == pool_for[name]
    return {d['metadata']['name']: d['metadata']['generation'] for d in deployments}


def drain(fleet, slots, pool_for):
    cluster = fleet.cluster
    cluster.retry(lambda _: held_slots(cluster) == [] and objects(cluster, 'pods', WORKERS_LABEL) == [],
                  timeout=timedelta(seconds=180))
    assert not any(running_builds(cluster).values())
    assert json.loads(cluster.kube1.succeed(f'cat {PINNED_UIDS}')) == fleet.uids
    return cold_inventory(objects(cluster, 'deploy', WORKERS_LABEL), fleet.uids, slots, pool_for)


def controller(resource, kind):
    [owner] = [ref for ref in resource['metadata']['ownerReferences'] if ref.get('controller') is True]
    assert owner['kind'] == kind and owner['uid'] and owner['name']
    return owner['name'], owner['uid']


def observe(fleet, evidence, request, pool_for, attempt):
    # The builder prints the lane (not its trigger ID). Bind its sandbox to
    # the claimed Pod and independently check the actual Node's pool label.
    cluster = fleet.cluster
    evidence.submitted[request.lane] = request
    cluster.retry(lambda _: any(running_builds(cluster).values()), timeout=timedelta(seconds=300))
    [(node, job)] = [(n, job) for n, job in running_builds(cluster).items() if job]
    assert job[1] == request.lane, job
    pods = objects(cluster, 'pods', WORKERS_LABEL)
    evidence.bind_process(node, request.lane, pods, held_slots(cluster), attempt)
    grant = evidence.physical[request.run_id, attempt]
    [pod] = [p for p in pods if p['metadata']['uid'] == grant.actor]
    worker = pod['metadata']['labels']['hydra.io/worker']
    rs = controller(pod, 'ReplicaSet')
    matches = [obj for obj in objects(cluster, 'replicasets', WORKERS_LABEL)
               if (obj['metadata']['name'], obj['metadata']['uid']) == rs]
    assert len(matches) == 1, 'worker Pod has no unique owning ReplicaSet'
    [replica] = matches
    assert not replica['metadata'].get('deletionTimestamp')
    assert controller(replica, 'Deployment') == (worker, fleet.uids[worker]), 'wrong owning Deployment'
    assert worker_state(cluster)[worker] == (fleet.uids[worker], 1)
    pool = pool_for[worker]
    labels = json.loads(cluster.kube1.succeed(f'k3s kubectl get node {node} -o json'))['metadata']['labels']
    assert labels[BUILDER] == pool == pod['spec']['nodeSelector'][BUILDER]
    live_container(cluster.builders[node], pod, job)
    print('Demo build:', request.lane, node, pool, grant, flush=True)
    return pool


def place_b(cluster, evidence, request, pool_for, first_pool):
    # Two jobs need not naturally visit both pools. With all builders cold
    # and cordoned, move only an unused grant, and only if it would repeat A.
    cluster.retry(lambda _: len(held_slots(cluster)) == 1, timeout=timedelta(seconds=180))
    [row] = held_slots(cluster)
    key, claimant, operation, state, actor = row
    assert not state and not actor
    slots = evidence.expected_slots
    [name] = [n for n, slot in slots.items() if slot == dict(claimant=claimant, operation=operation)]
    if pool_for[name] != first_pool:
        return 0
    target = next(slot for n, slot in slots.items() if pool_for[n] != first_pool)
    evidence.physical[request.run_id, 0] = ObservedGrant(int(key), int(operation), int(claimant), None)
    cluster.kube1.succeed(f'replan-probe replan-unused --lane b --trigger-id {request.trigger_id} '
                          f'--claimant {claimant} --fallback {target["claimant"]} > /tmp/replacement.json')
    reply = json.loads(cluster.kube1.succeed('cat /tmp/replacement.json'))
    assert reply == dict(action='replanned', assignment=1, **target), reply
    assert held_slots(cluster) == [[key, target['claimant'], target['operation'], '', '']]
    return 1


def run(fleet: FixedFleet, slots, pool_for):
    cluster = fleet.cluster
    kube1 = cluster.kube1
    evidence = BuildEvidence(slots, {})
    with cluster.subtest('Four pinned cold slots and a claimed demo A build'):
        drain(fleet, slots, pool_for)
        nodes = json.loads(kube1.succeed(f'k3s kubectl get nodes -l {BUILDER} -o json'))['items']
        assert {n['metadata']['name'] for n in nodes} == cluster.builders.keys()
        assert Counter(n['metadata']['labels'][BUILDER] for n in nodes) == Counter(pool_for.values())
        a = DemoRun(cluster.gateway, 'a', 'pooled-a')
        first_pool = observe(fleet, evidence, a, pool_for, 0)

    with cluster.subtest('Evacuate kube2 and replace both coordinators on kube1 before B'):
        before = fleet.initial_clients['coordinator']
        # Spreading is a preference. The service-node cut always takes an
        # evaluator; the ensuing rollout must replace *both* coordinators.
        survivors = fleet.lose_service_node(fleet.initial_clients)
        assert before.isdisjoint(survivors['coordinator'])
        # Rollout readiness can precede termination. Do not let an old
        # coordinator remain a candidate to process the fresh request.
        def only_successors(_):
            pods = objects(cluster, 'pods', 'app.kubernetes.io/name=coordinator')
            return {p['metadata']['uid'] for p in pods} == survivors['coordinator']

        cluster.retry(only_successors, timeout=timedelta(seconds=120))

        def survivor():
            assert json.loads(kube1.succeed('k3s kubectl get node kube2 -o json'))['spec']['unschedulable'] is True
            check_survivor(cluster, *fleet.service_limits)
            check_clients(cluster, survivors)
            assert set(ready_services(cluster, 'coordinator').values()) == {
                (uid, 'kube1') for uid in survivors['coordinator']}

        out_a = a.wait(300)
        drain(fleet, slots, pool_for)
        survivor()

    with cluster.subtest('Run fresh demo B on the other builder pool while kube2 stays cordoned'):
        builders = ' '.join(cluster.builders)
        kube1.succeed(f'k3s kubectl cordon {builders}')
        b = DemoRun(cluster.gateway, 'b', 'pooled-b')
        attempt = place_b(cluster, evidence, b, pool_for, first_pool)
        kube1.succeed(f'k3s kubectl uncordon {builders}')
        assert observe(fleet, evidence, b, pool_for, attempt) != first_pool
        out_b = b.wait(300)
        assert out_a != out_b

    with cluster.subtest('Drain all four slots, recover both signed outputs and replay on kube1'):
        cold = drain(fleet, slots, pool_for)
        survivor()
        for request in (a, b):
            request.recover(fleet.recover)

        def snapshot():
            record = json.loads(kube1.succeed(f'cmp /tmp/boot.json {RECEIPTS} && cat {RECEIPTS}'))
            assert isinstance(record, dict)
            return settled_fleet(cluster.infra, [a, b], None, recoveries=fleet.recoveries,
                                 physical=evidence.physical, shared_record=record, unused=b.run_id if attempt else None)

        settled = snapshot()
        for request, path in ((a, out_a), (b, out_b)):
            request.replay()
            assert request.wait(30) == path
        assert cold == drain(fleet, slots, pool_for)
        assert settled == snapshot()
        survivor()
