# Only for the isolated two-worker K3s fixture. Exercise an actual admission
# against a no-show decision made while that worker is still unscheduled.
# Claimed launches survive both operator and direct CLI calls. Use a
# separate journal-only fixture to reach the post-fence failure windows.
from datetime import timedelta
import json
import shlex
import time

from runner import DemoRun
from settlement import _BUILDS, _CHILDREN, ObservedGrant, read_evidence, unique_by

from build_process import live_container, require_container_gone, running_build
from k3s_cluster import Cluster


def claim_sql(sql):
    return 'su - postgres -c ' + shlex.quote('psql -XAtqw -v ON_ERROR_STOP=1 -d managed -c ' + shlex.quote(sql))


def wait_for_activation(cluster: Cluster, uids):
    # One Kubernetes list, not two independent observations of desired
    # replicas. The SQL samples below are for diagnosis, not a joint snapshot
    # or a second way to satisfy the assertion. No re-submission or scale call.
    started = time.monotonic()
    previous = None
    parents = """SELECT json_build_array(request_id,r.state,winning_operation,held,frontier,total)
      FROM hydra_resource_reserved.recoverable_requests r
      LEFT JOIN hydra_resource_reserved.recoverable_grants g USING(request_id,generation)
      LEFT JOIN hydra_resource_reserved.slot_grants USING(request_id,generation,operation)
      LEFT JOIN hydra_resource_reserved.report_cursor USING(request_id,generation,operation)
      ORDER BY request_id,assignment"""
    builds = """SELECT json_build_array(invocation,request_id,r.state,operation,assignment,held,claimant,l.state)
      FROM hydra_realization_registration.bindings b
      LEFT JOIN hydra_resource_reserved.recoverable_requests r USING(request_id)
      LEFT JOIN hydra_resource_reserved.recoverable_grants g USING(request_id,generation)
      LEFT JOIN hydra_resource_reserved.slot_grants USING(request_id,generation,operation)
      LEFT JOIN hydra_resource_reserved.launches l USING(request_id,generation,assignment)
      ORDER BY request_id,assignment"""

    def sample(db, sql):
        return [json.loads(line) for line in cluster.rows(db, sql).splitlines()]

    def activated(last):
        nonlocal previous
        deps = json.loads(cluster.kube1.succeed(f'{cluster.k} get deployments -l hydra.io/autoscale=true -o json'))['items']
        assert {d['metadata']['name']: d['metadata']['uid'] for d in deps} == uids
        replicas = {d['metadata']['name']: d['spec']['replicas'] for d in deps}
        snapshot = (replicas, sample('ledger_a', parents), sample('ledger_b', parents), sample('managed', builds))
        if snapshot != previous or last:
            print(f'Activation +{time.monotonic() - started:.2f}s: desired, ledger A/B, builds:', snapshot, flush=True)
            previous = snapshot
        return replicas == {'worker-a': 1, 'worker-b': 1}

    cluster.retry(activated, timeout=timedelta(seconds=120))


def pending_burst(cluster: Cluster):
    rows = [json.loads(line) for line in cluster.infra.succeed(claim_sql(_BUILDS)).splitlines()]
    assert len(rows) == 2
    grants = unique_by(rows, lambda row: row[7])
    assert set(grants) == {19, 20}
    for row in rows:
        assert row[1:4] == [0, 'pending', row[4]] and row[5:7] == [0, True] and row[10:12] == [None, None], row[:12]
    return grants


def claim_pod(cluster: Cluster, name):
    [pod] = json.loads(cluster.kube1.succeed(f'{cluster.k} get pod -l hydra.io/worker=worker-{name} -o json'))['items']
    assert not pod['metadata'].get('deletionTimestamp')
    return pod


def fence_claim(cluster: Cluster, grant, actor):
    # Local fault injector only: observe the real immutable descriptor, use
    # the pinned worker journal against that launch, never supply a release.
    request, operation, claimant = grant[0], grant[4], grant[7]
    assert grant[1:4] == [0, 'pending', operation]
    assert grant[5:11] == [0, True, claimant, 'claimed', actor.encode().hex(), None]
    [descriptor] = cluster.rows('managed',
        "SELECT convert_from(descriptor,'UTF8') FROM hydra_resource_reserved.recoverable_grants "
        f"WHERE request_id={request} AND generation=0 AND operation={operation} AND claimant={claimant}").splitlines()
    # Reuse the VM's verified control profile, substituting only the CA
    # mount point. The descriptor and service file are not operator output.
    cfg = ('let b = builtins.fromJSON (builtins.readFile /tmp/boot.json); '
           'worker = f.workerConfig { receiptA = b.receipt_a; claimant = "' + str(claimant) + '"; '
           'cacheBucket = "unused"; region = "us-east-2"; }; '
           'in worker // { postgres = worker.postgres // { serviceFile = "/run/fixture.pg"; }; }')
    cluster.kube1.succeed(f"umask 077; sed 's|/run/hydra/postgres/ca.pem|{cluster.tls_ca}|g' /tmp/hydra-postgres-control.conf > /run/fixture.pg",
                  f'render-eks-fleet-manifest {shlex.quote(cfg)} > /run/fixture.json',
                  f'fence-fixture /run/fixture.json {request} {operation} {shlex.quote(descriptor)} fence-fixture {shlex.quote(actor)}')


def stale_unused_decision(cluster: Cluster, burst):
    kube3, kube4 = cluster.builders['kube3'], cluster.builders['kube4']
    pending = claim_pod(cluster, 'b')
    assert pending['status']['phase'] == 'Pending' and not pending['spec'].get('nodeName')
    assert pending['metadata']['labels']['hydra.io/claimant'] == '20'
    target_uid = pending['metadata']['uid']
    active = claim_pod(cluster, 'a')
    assert active['spec']['nodeName'] == 'kube3'
    active_uid = active['metadata']['uid']
    cluster.retry(lambda _: running_build(kube3), timeout=timedelta(seconds=70))
    original = running_build(kube3)
    before = pending_burst(cluster)
    assert before[19][8:10] == ['claimed', active_uid.encode().hex()] and before[20][8:10] == [None, None]
    children = [json.loads(line) for line in cluster.infra.succeed(claim_sql(_CHILDREN)).splitlines()]
    requests = {child[0]: child[1] for child in children}
    runs = {r.run_id: r for r in burst}
    assert len(requests) == len(children) == 2 and set(requests.values()) == runs.keys()
    late = runs[requests[before[20][0]]]
    assert original and original[1] == runs[requests[before[19][0]]].lane != late.lane

    # Occupied fallback: the packaged preflight must not dispatch. With
    # no fallback the very same preflight can legitimately pass. Stop
    # *that invocation* between kubectl execs, not the scheduler or DB.
    decision = (f'replan-probe replan-unused --lane {late.lane} '
                f'--trigger-id {shlex.quote(late.trigger_id)} --claimant 20')
    refusal = cluster.kube1.fail(decision + ' --fallback 19 2>&1')
    assert 'already occupied' in refusal, refusal
    cluster.kube1.succeed('test ! -e /run/replan/dispatches')
    [initial] = cluster.inspect_grants(late, before[20][0], before[20][4])
    assert initial == dict(assignment=0, claimant='20', operation=str(before[20][4]),
                           launch=None, actor=None, quiet=None, held=True), initial
    cluster.kube1.succeed('systemd-run --unit=late-decision --service-type=exec -p RuntimeMaxSec=100 '
                  '-p StandardOutput=file:/run/replan/out -p StandardError=file:/run/replan/err '
                  '--setenv=DELAY_WRITE=yes /run/current-system/sw/bin/' + decision)
    cluster.kube1.wait_until_succeeds('test -e /run/replan/ready', timeout=timedelta(seconds=15))
    dispatch = cluster.kube1.succeed('cat /run/replan/dispatches').splitlines()
    assert len(dispatch) == 1 and dispatch[0].endswith(
        f'/bin/hydra-replan-unused-v2 /run/hydra/config/lane-{late.lane}-schedule.json {late.trigger_id} 20'), dispatch
    assert claim_pod(cluster, 'b')['metadata']['uid'] == target_uid
    assert before == pending_burst(cluster) and not running_build(kube4)
    cluster.kube1.succeed('k3s kubectl uncordon kube4')
    cluster.retry(lambda _: running_build(kube4), timeout=timedelta(seconds=45))
    arrived = claim_pod(cluster, 'b')
    assert arrived['metadata']['uid'] == target_uid and arrived['spec']['nodeName'] == 'kube4'
    job = running_build(kube4)
    assert job and job[1] == late.lane and running_build(kube3) == original
    live = live_container(kube4, arrived, job)
    active_grants = pending_burst(cluster)
    assert before[19] == active_grants[19]
    granted = before[20].copy()
    granted[8:10] = ['claimed', target_uid.encode().hex()]
    assert active_grants[20] == granted
    cluster.kube1.succeed('timeout 5 bash -c "echo dispatch >/run/replan/gate"')
    cluster.kube1.wait_until_succeeds('systemctl is-failed late-decision', timeout=timedelta(seconds=20))
    cluster.kube1.succeed('test "$(systemctl show late-decision -p ExecMainStatus --value)" = 1',
                  'test -f /run/replan/out && test ! -s /run/replan/out')
    error = cluster.kube1.succeed('cat /run/replan/err')
    assert 'Retirement raced a claim' in error and 'Unconfirmed replan' in error, error
    assert running_build(kube4) == job and running_build(kube3) == original
    after = pending_burst(cluster)
    assert after == active_grants
    [current] = cluster.inspect_grants(late, granted[0], granted[4])
    assert current == {**initial, 'launch': 'claimed', 'actor': target_uid}, current
    refusal = cluster.kube1.fail(decision + ' 2>&1')
    assert 'Launch already recorded' in refusal and 'No retirement sent' in refusal, refusal
    assert cluster.kube1.succeed('cat /run/replan/dispatches').splitlines() == dispatch and after == pending_burst(cluster)
    print('H11: guarded operator lost the claim race; exit 1, no success, second dispatch or fencing; '
          f'{late.trigger_id} still claimed by the same live Pod with the original hold')
    # A direct call must also preserve this same active grant. The fault
    # injection below is a different operation, not a retry policy.
    direct = (f'{cluster.k} exec deployment/coordinator -c scheduler -- hydra-scheduler-postgres '
              f'replan-unused-managed-warm-group /run/hydra/config/lane-{late.lane}-schedule.json '
              f'{shlex.quote(late.trigger_id)} 20')
    assert cluster.kube1.succeed(direct).strip() == 'claimed'
    assert pending_burst(cluster) == active_grants
    fence_claim(cluster, granted, target_uid)
    assert running_build(kube4) == job and running_build(kube3) == original
    after = pending_burst(cluster)
    granted[8] = 'retired-claimed'
    assert before[19] == after[19] and after[20] == granted
    [current] = cluster.inspect_grants(late, granted[0], granted[4])
    assert current == {**initial, 'launch': 'retired-claimed', 'actor': target_uid}, current
    print('H11: separate test journal fence retired this same claim without a join or release')
    grants = {(requests[r[0]], 0): ObservedGrant(r[0], r[4], r[7], bytes.fromhex(r[9]).decode()) for r in after.values()}
    return grants, late, granted, live, job


def interrupt_before_join(cluster: Cluster, fenced, live, job):
    kube4 = cluster.builders['kube4']
    # Counterexample if omitted: the worker finishes, records
    # whole-action-joined and releases the slot while the request stays
    # pending. That is NOT a held lost-worker grant (see H11).
    pod = claim_pod(cluster, 'b')
    assert live_container(kube4, pod, job) == live
    assert pending_burst(cluster)[20] == fenced
    cluster.kube1.succeed('k3s kubectl cordon kube4',
                  f"{cluster.k} delete pod {pod['metadata']['name']} --grace-period=1 --wait=true")
    require_container_gone(kube4, live)
    assert pending_burst(cluster)[20] == fenced


def recover_fenced_worker(cluster: Cluster, grants, late, fenced, live, peer):
    kube3, kube4 = cluster.builders['kube3'], cluster.builders['kube4']
    # Wait for the other worker to drain; require a fresh Pod when it
    # gets the replacement. A new unscheduled worker-b is NOT the victim.
    # Require both node-level termination of the exact victim and its hold.
    uid, _ = live
    interrupted = grants[late.run_id, 0]
    assert (interrupted.request, interrupted.claimant, interrupted.actor) == (fenced[0], 20, uid)
    assert peer.output and peer.run_id != late.run_id
    cluster.kube1.wait_until_succeeds(
        f"{cluster.k} get pods -l hydra.io/worker=worker-a -o json | jq -e '.items == []'",
        timeout=timedelta(seconds=180))

    def still_held():
        require_container_gone(kube4, live)
        assert not running_build(kube3)
        rows = [json.loads(line) for line in cluster.infra.succeed(claim_sql(_BUILDS)).splitlines()]
        assert len(rows) == 2 and [row for row in rows if row[6]] == [fenced], [row[:11] for row in rows]
        [done] = [row for row in rows if not row[6]]
        assert done[0] == grants[peer.run_id, 0].request and done[2] == 'succeeded' and done[10] and done[11]

    still_held()
    status = late.read()
    [build] = status['builds']
    assert status['evaluation']['status'] == 'succeeded' and status['status'] == build['status'] == 'pending'
    assert not build.get('reportedPath')
    late.replay()
    still_held()
    print(f'H11: peer drained, fenced container gone before join, {uid} still held, no quiet or success after replay')
    command = (f'{cluster.k} exec deployment/coordinator -c scheduler -- hydra-scheduler-postgres '
               f'replan-lost-managed-warm-group /run/hydra/config/lane-{late.lane}-schedule.json '
               f'{shlex.quote(late.trigger_id)} 20')
    # A different real Pod UID, even one that also terminated, is not proof.
    other = grants[peer.run_id, 0].actor
    assert other and other != uid
    refusal = cluster.kube1.fail(f'{command} {shlex.quote(other)} 19 2>&1')
    assert 'different worker instance' in refusal, refusal
    still_held()
    recovery = (f'replan-probe replan-lost --lane {late.lane} --trigger-id {shlex.quote(late.trigger_id)} '
                '--claimant 20 --fallback 19 --vanished-pod-uid ')
    refusal = cluster.kube1.fail(recovery + shlex.quote(other) + ' 2>&1')
    assert 'Expected this exact claimed Pod' in refusal and 'No retirement sent' in refusal, refusal
    still_held()
    result = json.loads(cluster.kube1.succeed(recovery + shlex.quote(uid)))
    dispatches = cluster.kube1.succeed('cat /run/replan/dispatches').splitlines()
    assert len(dispatches) == 2 and dispatches[1].endswith(
        f'/bin/hydra-replan-lost-v2 /run/hydra/config/lane-{late.lane}-schedule.json {late.trigger_id} 20 {uid} 19')
    assert result['action'] == 'replanned' and result['claimant'] == '19' and result['assignment'] == 1, result
    grants[late.run_id, 0] = interrupted._replace(retirement='pod-terminated:' + uid)
    cluster.retry(lambda _: running_build(kube3), timeout=timedelta(seconds=150))
    job = running_build(kube3)
    assert job and job[1] == late.lane
    fresh, _ = live_container(kube3, claim_pod(cluster, 'a'), job)
    assert fresh not in (uid, other)
    require_container_gone(kube4, live)
    rows = [json.loads(line) for line in cluster.infra.succeed(claim_sql(_BUILDS)).splitlines()]
    [current] = [row for row in rows if row[6]]
    operation = int(result['operation'])
    assert len(rows) == 3 and current[:12] == [interrupted.request, 0, 'pending', operation, operation, 1,
                                                True, 19, 'claimed', fresh.encode().hex(), None, None], current[:12]
    old, new = cluster.inspect_grants(late, interrupted.request, operation)
    assert old['actor'] == uid and old['quiet'] == 'pod-terminated:' + uid and not old['held'], old
    assert new == dict(assignment=1, operation=str(operation), claimant='19', held=True,
                       launch='claimed', actor=fresh, quiet=None), new
    assert running_build(kube3) == job
    grants[late.run_id, 1] = ObservedGrant(interrupted.request, operation, 19, fresh)
    cluster.kube1.succeed('k3s kubectl uncordon kube4')
    print(f'H11: wrong UID refused; {uid} terminated, original request {interrupted.request} now executing on {fresh}')


def observe_rescued_build(cluster: Cluster, run, earlier):
    kube3, kube4 = cluster.builders['kube3'], cluster.builders['kube4']
    # Reuse the demo/a derivation deliberately. Merely observing its path
    # in the cache, or a warm artifact, would not prove cold execution.
    nodes = {kube3: ('a', 19), kube4: ('b', 20)}

    def running(last):
        active = [(n, running_build(n)) for n in nodes]
        active = [(n, job) for n, job in active if job]
        if not active:
            if last:
                print('No fresh sandbox observed after evaluator loss')
            return False
        [(vm, job)] = active
        assert job[1] == run.lane
        name, claimant = nodes[vm]
        pod = claim_pod(cluster, name)
        actor = pod['metadata']['uid']
        assert actor not in {prior.actor for prior in earlier.values()}
        assert pod['spec']['nodeName'] == vm.name and int(pod['metadata']['labels']['hydra.io/claimant']) == claimant
        rows = [json.loads(line) for line in cluster.infra.succeed(claim_sql(_BUILDS)).splitlines()]
        [grant] = [row for row in rows if row[6]]
        assert grant[1:4] == [0, 'pending', grant[4]] and grant[5:12] == [
            0, True, claimant, 'claimed', actor.encode().hex(), None, None]
        children = [json.loads(line) for line in cluster.infra.succeed(claim_sql(_CHILDREN)).splitlines()]
        [child] = [c for c in children if c[1] == run.run_id]
        assert child[0] == grant[0] and running_build(vm) == job
        earlier[run.run_id, 0] = ObservedGrant(grant[0], grant[4], claimant, actor)
        print('Fresh physical build after successor selection:', run.trigger_id, actor, job)
        return True

    cluster.retry(running, timeout=timedelta(seconds=150))


def recover_joined_worker(cluster: Cluster, grants, earlier):
    kube3, kube4 = cluster.builders['kube3'], cluster.builders['kube4']
    # In contrast to interrupt_before_join, leave the fenced Pod alone.
    # Gate recovery on an affirmative join in the ledger, not a missing Pod.
    slots = {19: ('a', kube3), 20: ('b', kube4)}
    empty = f"{cluster.k} get pods -l hydra.io/autoscale=true -o json | jq -e '.items == []'"
    cluster.kube1.wait_until_succeeds(empty, timeout=timedelta(seconds=150))
    request = DemoRun(cluster.gateway, 'b', 'k3s-fenced-join', force=True)
    rid = request.run_id
    assert rid not in {r for r, _ in grants}
    observe_rescued_build(cluster, request, grants)
    first = grants[rid, 0]
    key, op, slot, actor, _ = first
    name, vm = slots[slot]
    fallback, = slots.keys() - {slot}
    other_name, other = slots[fallback]
    job = running_build(vm)
    assert job and job[1] == request.lane and not running_build(other)
    live = live_container(vm, claim_pod(cluster, name), job)
    assert live[0] == actor
    data = read_evidence(cluster.rows)
    # No replay or retirement of this fourth request can rewrite the
    # already-settled histories, or the new evaluator's delivery.
    for lane in earlier['lanes']:
        for table, records in earlier['lanes'][lane].items():
            assert all(row in data['lanes'][lane][table] for row in records), (lane, table)
    assert all(child in data['children'] for child in earlier['children'])
    [row] = [r for r in data['builds'] if r[0] == key]
    assert row[:12] == [key, 0, 'pending', op, op, 0, True, slot, 'claimed', actor.encode().hex(), None, None]
    assert [r for r in data['builds'] if r[0] != key] == earlier['builds']
    direct = (f'{cluster.k} exec deployment/coordinator -c scheduler -- hydra-scheduler-postgres '
             f'replan-unused-managed-warm-group /run/hydra/config/lane-b-schedule.json {request.trigger_id} {slot}')
    assert cluster.kube1.succeed(direct).strip() == 'claimed'
    assert read_evidence(cluster.rows) == data
    fence_claim(cluster, row, actor)
    cmd = (f'replan-probe replan-quiesced --lane b --trigger-id {request.trigger_id} '
           f'--claimant {slot} --fallback {fallback}')
    before = cluster.kube1.succeed('cat /run/replan/dispatches').splitlines()
    error = cluster.kube1.fail(cmd + ' 2>&1')
    assert 'Expected released work' in error and 'No retirement sent' in error, error
    row[8] = 'retired-claimed'
    assert read_evidence(cluster.rows) == data
    assert live_container(vm, claim_pod(cluster, name), job) == live and not running_build(other)
    print(f'H11: refused replan-quiesced while {actor} was executing and charged')

    def released(last):
        builds = [json.loads(line) for line in cluster.rows('managed', _BUILDS).splitlines()]
        [current] = [r for r in builds if r[0] == key]
        if last:
            print('Waiting for the original claim to join:', current[:12])
        return not current[6] and current[10] is not None

    cluster.retry(released, timeout=timedelta(seconds=160))
    row[6], row[10] = False, b'whole-action-joined'.hex()
    grants[rid, 0] = first._replace(retirement='whole-action-joined')
    request.replay()
    status = request.read()
    [build] = status['builds']
    assert status['evaluation']['status'] == 'succeeded' and status['status'] == build['status'] == 'pending'
    assert not build.get('reportedPath')
    cluster.kube1.wait_until_succeeds(empty, timeout=timedelta(seconds=150))
    require_container_gone(vm, live)
    assert read_evidence(cluster.rows) == data
    assert cluster.kube1.succeed('cat /run/replan/dispatches').splitlines() == before
    [closed] = cluster.inspect_grants(request, key, op)
    assert closed == dict(assignment=0, claimant=str(slot), operation=str(op), launch='retired-claimed',
                          actor=actor, held=False, quiet='whole-action-joined'), closed
    result = json.loads(cluster.kube1.succeed(cmd))
    assert result['action'] == 'replanned' and result['assignment'] == 1 and result['claimant'] == str(fallback)
    replacement = int(result['operation'])
    assert replacement != op
    error = cluster.kube1.fail(cmd + ' 2>&1')
    assert 'Wrong state or operation' in error and 'No retirement sent' in error, error
    issued = cluster.kube1.succeed('cat /run/replan/dispatches').splitlines()
    assert issued[:-1] == before and issued[-1].endswith(
        f'/bin/hydra-replan-quiesced-v2 /run/hydra/config/lane-b-schedule.json {request.trigger_id} {slot} {fallback}')
    cluster.retry(lambda _: running_build(other), timeout=timedelta(seconds=150))
    new_job = running_build(other)
    assert new_job and new_job[1] == request.lane and not running_build(vm)
    fresh, _ = live_container(other, claim_pod(cluster, other_name), new_job)
    assert fresh not in {g.actor for g in grants.values()}
    old, active = cluster.inspect_grants(request, key, replacement)
    assert old == closed and active == dict(assignment=1, operation=str(replacement), claimant=str(fallback),
                                            held=True, launch='claimed', actor=fresh, quiet=None)
    grants[rid, 1] = ObservedGrant(key, replacement, fallback, fresh)
    assert running_build(other) == new_job
    print(f'H11: {actor} joined and released, no death evidence. One replacement dispatched: {key} on {fresh}')
    return request, data
