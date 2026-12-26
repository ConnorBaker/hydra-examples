"""Real ten-request backlog, worker loss and an independent late no-show."""

from dataclasses import dataclass, field
from datetime import timedelta
import json
import re
import shlex

from rescue import settled_fleet
from runner import DemoRun
from settlement import ObservedGrant, unique_processes

from build_process import live_container, require_container_gone, running_build
from k3s_cluster import Cluster
from k3s_services import FixedFleet
from service_budget import check_clients, check_survivor


WORKERS_LABEL = 'hydra.io/autoscale=true'
SCALER_LABEL = 'app.kubernetes.io/name=scaler'


def held_slots(cluster: Cluster):
    sql = ("SELECT s.request_id,g.claimant,s.operation,l.state,convert_from(l.instance,'UTF8') "
           "FROM hydra_resource_reserved.slot_grants s "
           "LEFT JOIN hydra_resource_reserved.recoverable_grants g USING(request_id,generation,operation) "
           "LEFT JOIN hydra_resource_reserved.launches l USING(request_id,generation,assignment) "
           "WHERE s.held ORDER BY s.request_id")
    rows = cluster.infra.succeed('su - postgres -c ' + shlex.quote('psql -d managed -Atc ' + shlex.quote(sql)))
    held = [row.split('|') for row in rows.splitlines()]
    assert len(held) <= 8 and len({r[2] for r in held}) == len(held), held
    return held


def objects(cluster: Cluster, kind, label):
    return json.loads(cluster.kube1.succeed(f'{cluster.k} get {kind} -l {label} -o json'))['items']


def running_builds(cluster: Cluster):
    return unique_processes({name: running_build(m) for name, m in cluster.builders.items()})


def staging_reads(cluster: Cluster, path):
    assert re.fullmatch(r'[0-9a-z]{32}[.]narinfo|nar/[0-9a-z]+[.]nar', path), path
    # Only successful downloads from this TLS-only virtual host count.
    # Ignore any metadata HEAD, timeout or unrelated input.
    rows = cluster.infra.succeed(f"awk '$2 == \"GET\" && $3 == \"/{path}\" && $4 == 200 {{print $1}}' /var/log/nginx/staging.log")
    return set(rows.splitlines())


@dataclass
class BuildEvidence:
    """Correlate submitted triggers and real processes for this run only."""

    expected_slots: dict[str, dict[str, str]]
    submitted: dict[str, DemoRun]
    physical: dict[tuple[int, int], ObservedGrant] = field(default_factory=dict)

    def bind_process(self, node_name, trigger, pods_now, held_now, attempt):
        # The process determines the job, the Pod identifies the physical
        # instance and the independently rendered model supplies the grant.
        [pod] = [p for p in pods_now if p['spec'].get('nodeName') == node_name and
                 p['status']['phase'] == 'Running' and not p['metadata'].get('deletionTimestamp')]
        meta = pod['metadata']
        who = meta['uid']
        target = self.expected_slots[meta['labels']['hydra.io/worker']]
        assert target['claimant'] == meta['labels']['hydra.io/claimant']
        [grant] = [row for row in held_now if row[4] == who]
        assert grant[1:4] == [target['claimant'], target['operation'], 'claimed'], grant
        key = (self.submitted[trigger].run_id, attempt)
        assert key not in self.physical, (key, grant)
        self.physical[key] = ObservedGrant(int(grant[0]), int(target['operation']), int(target['claimant']), who)

    def observe_late_builds(self, cluster: Cluster, triggers, attempt):
        missing = set(triggers)

        def late(last):
            newly = {m: job for m, job in running_builds(cluster).items() if job and job[1] in missing}
            if newly:
                current_pods = objects(cluster, 'pods', WORKERS_LABEL)
                held_now = held_slots(cluster)
                for m, job in newly.items():
                    self.bind_process(m, job[1], current_pods, held_now, attempt)
                    assert running_build(cluster.builders[m]) == job, (m, job)
                    missing.remove(job[1])
            if last and missing:
                print('Missing processes:', sorted(missing), 'held:', held_slots(cluster))
            return not missing

        cluster.retry(late, timeout=timedelta(seconds=360))


def run(fleet: FixedFleet, job_dir, expected_slots):
    cluster = fleet.cluster
    infra, kube1, kube2 = cluster.infra, cluster.kube1, cluster.kube2
    builders, k = cluster.builders, cluster.k
    uids, recoveries = fleet.uids, fleet.recoveries
    with cluster.subtest('Ten distinct forced evaluations; eight slots held before any builder can run'):
        nodes = ' '.join(builders)
        kube1.succeed(f'k3s kubectl cordon {nodes}')
        burst = []
        # Each evaluator may progress independently, but never rewrite either
        # source while that lane can still be evaluating its previous request.
        for first in range(0, 10, 2):
            for i, lane in enumerate('ab', start=first):
                tid = f'load-{i}'
                for m in (kube1, kube2):
                    m.succeed(f"echo 'import {job_dir}/{tid}.nix' > /var/lib/hydra-nix/load-{lane}.nix")
                burst.append(DemoRun(cluster.gateway, lane, tid, force=True))
            for run in burst[-2:]:
                cluster.retry(lambda _: run.read()['evaluation']['status'] == 'succeeded', timeout=timedelta(seconds=150))
        # The elected scaler and two schedulers are still working through the
        # cold backlog after the last evaluator has finished. Log the frontier,
        # not just an opaque retry timeout, especially on slower KVM hosts.
        previous_slots = []

        def reserved(last):
            held = held_slots(cluster)
            if held != previous_slots or last:
                print('Cold grant progress:', len(held), held, flush=True)
                previous_slots[:] = held
            if last and len(held) != 8:
                print(kube1.execute(f'{k} get pods -o wide; {k} logs -l app.kubernetes.io/name=coordinator -c scheduler --prefix --tail=20')[1])
            return len(held) == 8

        cluster.retry(reserved, timeout=timedelta(seconds=300))
        cluster.retry(lambda _: len(objects(cluster, 'pods', WORKERS_LABEL)) == 8, timeout=timedelta(seconds=120))
        assert not any(running_builds(cluster).values())
        before = held_slots(cluster)
        assert all(not row[4] for row in before), before
        print('Cold reservations:', before, flush=True)

    with cluster.subtest('Replace both scaler Pods with pending work, then admit late builder capacity'):
        old = check_clients(cluster, fleet.initial_clients)['scaler']
        assert len(old) == 2
        kube1.succeed(f'{k} delete pod -l {SCALER_LABEL}')
        cluster.rollout('scaler')
        rotated = check_clients(cluster)
        assert old.isdisjoint(rotated['scaler']) and rotated['coordinator'] == fleet.initial_clients['coordinator']
        assert held_slots(cluster) == before
        kube1.succeed(f'k3s kubectl uncordon {nodes}')

    with cluster.subtest('Eight simultaneous real Nix builds in two pools and two backlogged requests'):
        previous = {}

        def saturated(last):
            outputs = running_builds(cluster)
            if outputs != previous:
                print('Active builds:', outputs, held_slots(cluster), flush=True)
                previous.update(outputs)
            if last:
                print(outputs, held_slots(cluster), kube1.execute(
                    f'{k} get pods -o wide; {k} logs -l {WORKERS_LABEL} --prefix --tail=30; '
                    f'{k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=20')[1])
                for name, m in builders.items():
                    print(name, m.succeed("ps -eo comm,etime,args | grep -E 'nix|sleep|hydra' | cut -c1-185 | tail -20"))
            return all(outputs.values())

        cluster.retry(saturated, timeout=timedelta(seconds=360))
        active = running_builds(cluster)
        assert all(active.values()) and len({job for pid, job in active.values()}) == 8, active
        pods = objects(cluster, 'pods', WORKERS_LABEL)
        assert len(pods) == 8 and {p['spec']['nodeName'] for p in pods} == set(builders)
        assert {p['metadata']['labels']['hydra.io/worker'] for p in pods} == set(uids)
        slots = held_slots(cluster)
        assert {(r[1], r[3], r[4]) for r in slots} == {
            (p['metadata']['labels']['hydra.io/claimant'], 'claimed', p['metadata']['uid']) for p in pods
        }, slots
        assert [row[:3] for row in slots] == [row[:3] for row in before], (slots, before)
        observations = BuildEvidence(expected_slots, {r.trigger_id: r for r in burst})
        for builder, (_, trigger) in active.items():
            observations.bind_process(builder, trigger, pods, slots, 0)
        assert active == running_builds(cluster), active
        print('Concurrent builds:', active, 'claimed slots:', slots, flush=True)

    with cluster.subtest('Lose a claimed Spot worker and require positive termination evidence before replanning'):
        victim = next(p for p in pods if p['spec']['nodeSelector']['hydra.io/builder'] == 'burst')
        node = victim['spec']['nodeName']
        uid = victim['metadata']['uid']
        claimant = victim['metadata']['labels']['hydra.io/claimant']
        lost = next(r for r in burst if active[node][1] == r.trigger_id)
        live = live_container(builders[node], victim, active[node])
        kube1.succeed(f"k3s kubectl cordon {node}; {k} delete pod {victim['metadata']['name']} --grace-period=1 --wait=true")
        require_container_gone(builders[node], live)
        assert not running_builds(cluster)[node]
        assert any(r[4] == uid for r in held_slots(cluster))
        # Let other slots settle and drain the backlog before picking a free
        # On-Demand destination. No other worker may settle the lost charge.
        interrupted = observations.physical[lost.run_id, 0]
        assert (interrupted.claimant, interrupted.actor) == (int(claimant), uid)
        observations.physical[lost.run_id, 0] = interrupted._replace(retirement='pod-terminated:' + uid)
        backlog = set(observations.submitted) - {item[1] for item in active.values()}
        assert len(backlog) == 2
        observations.observe_late_builds(cluster, backlog, 0)
        for run in burst:
            if run is not lost:
                run.wait(420)
        cluster.retry(lambda _: len(held_slots(cluster)) == 1, timeout=timedelta(seconds=90))
        assert held_slots(cluster)[0][4] == uid
        require_container_gone(builders[node], live)
        fallback = next(p['metadata']['labels']['hydra.io/claimant'] for p in pods
                        if p['spec']['nodeSelector']['hydra.io/builder'] == 'steady')
        cmd = (f'{k} exec deployment/coordinator -c scheduler -- hydra-scheduler-postgres '
               f'replan-lost-managed-warm-group /run/hydra/config/lane-{lost.lane}-schedule.json '
               f'{lost.trigger_id} {claimant}')
        refusal = kube1.fail(f'{cmd} wrong-pod {fallback} 2>&1')
        assert 'different worker instance' in refusal, refusal
        # The five-VM case replaces a terminated Pod immediately. Here, use
        # two separate decisions via the packaged operator with the real pools.
        # First retire without a fallback. Neither the identity nor the original
        # registration may change while there is no charged assignment.
        flags = f'--lane {lost.lane} --trigger-id {lost.trigger_id} --claimant {claimant}'
        retire = f'replan-probe replan-lost {flags} --vanished-pod-uid {uid}'
        place = f'replan-probe replan-quiesced {flags} --fallback {fallback}'
        exact = f'{place} --vanished-pod-uid {uid}'
        assert kube1.succeed(retire).strip() == 'retired-claimed'

        def unheld():
            assert held_slots(cluster) == []
            [prior] = cluster.inspect_grants(lost, interrupted.request, interrupted.operation)
            assert prior == dict(assignment=0, operation=str(interrupted.operation), claimant=claimant,
                                 held=False, launch='retired-claimed', actor=uid, quiet='pod-terminated:' + uid), prior
            lost.replay()
            snapshot = lost.read()
            [pending] = snapshot['builds']
            assert snapshot['status'] == pending['status'] == 'pending' and not pending.get('reportedPath')

        unheld()
        for stale in (retire, place, f'{place} --vanished-pod-uid wrong-pod'):
            assert 'No retirement sent' in kube1.fail(stale + ' 2>&1')
        unheld()
        require_container_gone(builders[node], live)
        result = json.loads(kube1.succeed(exact))
        assert 'No retirement sent' in kube1.fail(exact + ' 2>&1')
        dispatched = kube1.succeed('cat /run/replan/dispatches').splitlines()
        assert len(dispatched) == 2, dispatched
        common = f'/run/hydra/config/lane-{lost.lane}-schedule.json {lost.trigger_id} {claimant}'
        assert dispatched[0].endswith(f'/bin/hydra-replan-lost-v2 {common} {uid}')
        assert dispatched[1].endswith(f'/bin/hydra-replan-quiesced-v2 {common} {fallback}')
        print('H11: exact Pod termination, pending and unheld across replay, one delayed replacement', flush=True)
        assert result['action'] == 'replanned' and result['claimant'] == fallback and result['assignment'] == 1, result
        print('Replanned', lost.trigger_id, uid, result, flush=True)
        kube1.succeed(f'k3s kubectl uncordon {node}')
        observations.observe_late_builds(cluster, [lost.trigger_id], 1)
        assert observations.physical[lost.run_id, 1][1:3] == (int(result['operation']), int(fallback))
        assert observations.physical[lost.run_id, 1].actor != uid
        assert lost.wait(420).endswith("-hydra-fleet-" + lost.trigger_id)

    with cluster.subtest('Verify idle drain, historical replay and independent recovery of every artifact'):
        cluster.retry(lambda _: not held_slots(cluster), timeout=timedelta(seconds=120))
        cluster.retry(lambda _: not objects(cluster, 'pods', WORKERS_LABEL), timeout=timedelta(seconds=180))
        assert {d['metadata']['name']: (d['metadata']['uid'], d['spec']['replicas']) for d in objects(cluster, 'deploy', WORKERS_LABEL)} == {
            name: (uid, 0) for name, uid in uids.items()}
        assert len({run.output for run in burst}) == 10 and len(observations.physical) == 11
        evidence = settled_fleet(infra, burst, None, recoveries=recoveries, reassigned=lost.run_id, physical=observations.physical,
                                 before_recovery=[run.run_id for run in burst])
        for run in burst:
            assert run.output and run.output.endswith('-hydra-fleet-' + run.trigger_id), run.output
            run.replay()
            run.recover(fleet.recover)
        assert settled_fleet(infra, burst, None, recoveries=recoveries, reassigned=lost.run_id, physical=observations.physical) == evidence

    with cluster.subtest('Reschedule all ten services and roll coordinators without an in-cluster staging cache'):
        # The scaler pair changed before saturation; compare against its replacement UIDs.
        survivors = fleet.lose_service_node(rotated)
        assert settled_fleet(infra, burst, None, recoveries=recoveries, reassigned=lost.run_id, physical=observations.physical) == evidence
        last_drv = infra.succeed('readlink -f /var/lib/hydra-test-inputs/load-10.drv').strip()
        assert re.fullmatch('/nix/store/[0-9a-z]{32}-hydra-fleet-load-10[.]drv', last_drv), last_drv
        info_path = last_drv.split('/')[-1][:32] + '.narinfo'
        artifact = infra.succeed(f"awk '$1 == \"URL:\" {{print $2}}' /var/lib/staging/{info_path}").strip()
        assert not staging_reads(cluster, info_path) and not staging_reads(cluster, artifact)

    with cluster.subtest('Retire an unclaimed grant, let its exact delayed Pod arrive and run only the replacement'):
        # Make an eleventh, distinct cold request AFTER the ten independent
        # recoveries. No worker can launch it while every builder is cordoned.
        kube1.succeed(f'k3s kubectl cordon {nodes}')
        for m in (kube1, kube2):
            m.succeed(f"echo 'import {job_dir}/load-10.nix' > /var/lib/hydra-nix/load-b.nix")
        late_run = DemoRun(cluster.gateway, 'b', 'load-10', force=True)
        observations.submitted[late_run.trigger_id] = late_run
        cluster.retry(lambda _: len(held_slots(cluster)) == 1, timeout=timedelta(seconds=180))
        [unclaimed] = held_slots(cluster)
        request_id, delayed, first_op, state, actor = unclaimed
        assert not state and not actor, unclaimed

        def pending_pod(last):
            current = objects(cluster, 'pods', WORKERS_LABEL)
            if last:
                print(kube1.execute(f'{k} get pods -o wide')[1])
            return len(current) == 1 and any(c['type'] == 'PodScheduled' and c.get('reason') == 'Unschedulable'
                                             for c in current[0]['status'].get('conditions', []))

        cluster.retry(pending_pod, timeout=timedelta(seconds=120))
        # Hold the *provider*, not the scheduler, to keep this Pod across
        # retirement. Otherwise a legitimate scale-in could erase our control.
        check_clients(cluster, survivors)
        kube1.succeed(f'{k} scale deployment/scaler --replicas=0')
        cluster.retry(lambda _: not objects(cluster, 'pods', SCALER_LABEL), timeout=timedelta(seconds=120))
        [pending] = objects(cluster, 'pods', WORKERS_LABEL)
        pinned = pending['metadata']
        assert pending['status']['phase'] == 'Pending' and not pending['spec'].get('nodeName')
        assert pinned['labels']['hydra.io/claimant'] == delayed and not pinned.get('deletionTimestamp')
        original = expected_slots[pinned['labels']['hydra.io/worker']]
        assert (original['claimant'], original['operation']) == (delayed, first_op)
        # Anti-affinity prevents concurrent workers on a node, not sequential
        # reuse of its source address. Pick a different, disjoint node pool.
        old_pool = pending['spec']['nodeSelector']['hydra.io/builder']
        new_pool = {'steady': 'burst', 'burst': 'steady'}[old_pool]
        target = next(slot for name, slot in expected_slots.items() if name.startswith(f'worker-{new_pool}-'))
        substitute = target['claimant']
        unused_cmd = (f'{k} exec deployment/coordinator -c scheduler -- hydra-scheduler-postgres '
                      'replan-unused-managed-warm-group /run/hydra/config/lane-b-schedule.json load-10')
        mismatch = 'grant is not a pending held assignment on the target claimant'
        assert mismatch in kube1.fail(f'{unused_cmd} {substitute} 2>&1')
        assert held_slots(cluster) == [unclaimed] and not any(running_builds(cluster).values())
        [grant] = cluster.inspect_grants(late_run, request_id, first_op)
        assert grant == dict(assignment=0, operation=first_op, claimant=delayed, held=True, launch=None, actor=None, quiet=None)
        observations.physical[late_run.run_id, 0] = ObservedGrant(int(request_id), int(first_op), int(delayed), None)
        result = json.loads(kube1.succeed(f'{unused_cmd} {delayed} {substitute} --require-replacement'))
        assert result == {'action': 'replanned', 'claimant': substitute, 'operation': target['operation'], 'assignment': 1}, result
        granted = [[request_id, substitute, target['operation'], '', '']]
        retired = {**grant, 'launch': 'retired-unused', 'held': False}
        replacement_slot = dict(assignment=1, operation=target['operation'], claimant=substitute,
                                held=True, launch=None, actor=None, quiet=None)

        def only_replacement_authorized():
            assert held_slots(cluster) == granted and not objects(cluster, 'pods', SCALER_LABEL)
            assert cluster.inspect_grants(late_run, request_id, target['operation']) == [retired, replacement_slot]
            assert not staging_reads(cluster, info_path) and not staging_reads(cluster, artifact), 'retired input fetched before replacement'

        # Retirement must already be durable, not a side effect of the repeat
        # command below or the replacement's later execution.
        only_replacement_authorized()
        kube1.succeed(f'k3s kubectl uncordon {nodes}')
        kube1.succeed(f"{k} wait --for=condition=Ready pod/{pinned['name']} --timeout=180s")
        [arrived] = objects(cluster, 'pods', WORKERS_LABEL)
        assert arrived['metadata']['uid'] == pinned['uid'] and arrived['status']['phase'] == 'Running'
        assert arrived['spec']['nodeName'] in builders and not any(running_builds(cluster).values())
        only_replacement_authorized()
        assert mismatch in kube1.fail(f'{unused_cmd} {delayed} {substitute} 2>&1')
        late_run.replay()
        only_replacement_authorized()
        kube1.succeed(f'{k} scale deployment/scaler --replicas=2')
        observations.observe_late_builds(cluster, [late_run.trigger_id], 1)
        current_grant = observations.physical[late_run.run_id, 1]
        assert current_grant.actor and current_grant.actor != pinned['uid']
        [replacement] = [p for p in objects(cluster, 'pods', WORKERS_LABEL) if p['metadata']['uid'] == current_grant.actor]
        # Flannel can masquerade the Pod's address as the worker node's IP.
        assert replacement['spec']['nodeSelector']['hydra.io/builder'] == new_pool
        assert replacement['spec']['nodeName'] != arrived['spec']['nodeName']
        clients = {replacement['status'][name] for name in ('hostIP', 'podIP')}
        assert clients.isdisjoint(arrived['status'][name] for name in ('hostIP', 'podIP'))

        def only_replacement_fetched():
            for requested in (info_path, artifact):
                readers = staging_reads(cluster, requested)
                assert readers and readers <= clients, (requested, readers, clients)

        only_replacement_fetched()
        print('Retired unused before arrival:', request_id, delayed, pinned['uid'], arrived['spec']['nodeName'],
              'replacement:', substitute, current_grant.actor, replacement['spec']['nodeName'], flush=True)
        assert current_grant == ObservedGrant(int(request_id), int(target['operation']), int(substitute), current_grant.actor)
        # replan-unused preserves a competing claim, but is still a mutating
        # command. Never use it as a status probe against the replacement.
        assert held_slots(cluster) == [[request_id, substitute, target['operation'], 'claimed', current_grant.actor]]
        assert late_run.wait(300).endswith('-hydra-fleet-load-10')
        cluster.retry(lambda _: not held_slots(cluster), timeout=timedelta(seconds=120))
        cluster.retry(lambda _: not objects(cluster, 'pods', WORKERS_LABEL), timeout=timedelta(seconds=180))
        assert {d['metadata']['name']: (d['metadata']['uid'], d['spec']['replicas']) for d in objects(cluster, 'deploy', WORKERS_LABEL)} == {
            name: (uid, 0) for name, uid in uids.items()}
        # Cover late reads through removal of both workers. One scaler alone
        # suffices for dispatch, not for the intended degraded service budget.
        only_replacement_fetched()
        cluster.rollout('scaler')
        check_survivor(cluster, *fleet.service_limits)
        after = check_clients(cluster)
        assert after['coordinator'] == survivors['coordinator'] and after['scaler'].isdisjoint(survivors['scaler'])
        old, new = cluster.inspect_grants(late_run, request_id, target['operation'], 'succeeded')
        assert old == retired, old
        assert new == dict(assignment=1, operation=target['operation'], claimant=substitute, held=False,
                           launch='retired-claimed', actor=current_grant.actor, quiet='whole-action-joined'), new
        assert len(observations.physical) == 13 and len({run.output for run in observations.submitted.values()}) == 11
        verified = settled_fleet(infra, list(observations.submitted.values()), None, recoveries=recoveries, reassigned=lost.run_id,
                                 unused=late_run.run_id, physical=observations.physical, before_recovery=[late_run.run_id])
        late_run.replay()
        late_run.recover(fleet.recover)
        assert settled_fleet(infra, list(observations.submitted.values()), None, recoveries=recoveries, reassigned=lost.run_id,
                             unused=late_run.run_id, physical=observations.physical) == verified
