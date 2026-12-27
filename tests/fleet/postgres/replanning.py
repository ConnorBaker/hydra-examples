import json
import os
import subprocess

from runner import DemoRun

from .entry import build_rows, inspect_assignment, validate_replan
from .fleet import Fleet
from .placement import held, settle_burst, wait_for_grant
from .provision import worker_config
from .runtime import free_port, run


def unused_fallback(fleet: Fleet, burst: dict, before):
    lab = fleet.lab
    # 5. Spot no-show -> retire unused & replan onto On-Demand at assignment 1!
    def assignment(lane):
        record = json.loads(inspect_assignment(fleet, lane, burst[lane].trigger_id))
        assert record['invocation'] == str(burst[lane].run_id) and record['state'] == 'pending'
        return record

    def preflight(snapshot, fallback, denial=None):
        grant = next(g for g in snapshot['assignments'] if g['held'])
        result = validate_replan(lab, json.dumps(snapshot), 'inspect', 'unused', snapshot['jobset'],
                                 snapshot['trigger'], grant['claimant'], grant['operation'], '', fallback, refusal=denial)
        if not denial:
            assert int(result) == grant['assignment'] + 1, result

    fresh = {lane: assignment(lane) for lane in burst}
    by_slot = {r['assignments'][0]['claimant']: lane for lane, r in fresh.items()}
    assert by_slot.keys() == {'19', '20'}
    steady, spot = by_slot['19'], by_slot['20']
    for snapshot in fresh.values():
        [g] = snapshot['assignments']
        assert g['assignment'] == 0 and g['held'] and not g['launch'] and not g['actor'] and not g['quiet']
    spot_cfg = fleet.cfg_files[f'lane-{spot}-schedule.json']
    spot_tid = burst[spot].trigger_id
    preflight(fresh[steady], '20', denial='already occupied')
    preflight(fresh[spot], '19', denial='already occupied')
    assert held(lab) == before
    # First request a fallback which definitely has its own held
    # assignment. Bypass the example operator only in this fixture.
    busy = run([fleet.scheduler, 'replan-unused-managed-warm-group', str(fleet.cfg_files[f'lane-{steady}-schedule.json']),
                burst[steady].trigger_id, '19', '20']).strip()
    dropped = assignment(steady)
    print('H11: requested busy fallback 20:', busy, dropped, flush=True)
    assert busy == 'retired-unused'
    fresh[steady]['assignments'][0].update(held=False, launch='retired-unused')
    for item in fresh.values():
        item['occupied'] = ['20']
    assert assignment(spot) == fresh[spot] and dropped == fresh[steady] and len(held(lab)) == 1
    burst[steady].replay()
    assert burst[steady].read()['status'] == 'pending'

    preflight(fresh[spot], '19')
    replanned = json.loads(run([fleet.scheduler, "replan-unused-managed-warm-group", str(spot_cfg), spot_tid, "20", "19"]))
    assert replanned == {"action": "replanned", "assignment": 1, "claimant": "19", "operation": "81"}, replanned

    preflight(assignment(spot), '20', denial='already tried')
    print('H11: preflight matched busy, free and previously tried fallback on the same jobsets', flush=True)
    return spot_cfg, spot_tid


def missing_receipt(lab, profile, trigger):
    result = subprocess.run([lab.paths['issuer'], '--recover-published-from-cache', str(profile), trigger],
                            text=True, capture_output=True)
    assert result.returncode and 'missing successful grouped realization receipt' in result.stderr, result.stderr
    return result.stderr


def worker_controls(fleet: Fleet):
    lab, install = fleet.lab, fleet.install
    # 6. Validate config.nix's workerConfig (S3 custody + staging cache) & recoveryConfig!
    bad_exec = lab.work / "bad-worker-exec"
    bad_exec.mkdir(exist_ok=True)
    bad_worker_cfg = worker_config(
        install, 'worker-bad-pub.json', '19', bad_exec.name, free_port(), cacheBucket='hydra-fleet-cache',
        signingKeyPath=str(lab.work / 'missing-signing-key'), compression='none',
        advertisedDerivationCaches={'builder': 'http://staging-cache.hydra-fleet.svc.cluster.local:8081'},
    )
    bad_worker = subprocess.run(
        [lab.paths['worker_pod'], str(bad_worker_cfg)],
        env=os.environ | {"HYDRA_WORKER_INSTANCE": "pod-uid-fail-closed-check"},
        text=True, capture_output=True,
    )
    assert bad_worker.returncode != 0 and "unexpected" not in bad_worker.stderr, bad_worker.stderr

    rec_dir = lab.work / "recovery-dir"
    rec_dir.mkdir(exist_ok=True)
    rec_profile = lab.write_json("recovery-profile.json", lab.nix_cfg("recoveryConfig", {
        "receipt": install.receipt_a, "cacheBucket": "hydra-fleet-cache", "region": "us-east-2",
        "trustedPublicKey": "hydra-test-1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        "directory": str(rec_dir.resolve()),
    }))
    missing_receipt(lab, rec_profile, 'burst-a')
    return rec_profile


def claimed_fallback(fleet: Fleet, spot_cfg, spot_tid):
    lab = fleet.lab
    # 7. Vanished claimed Pod -> wrong-actor refusal + retired-claimed quiescence + fallback replanning!
    run([
        lab.psql, "service=managed", "-v", "ON_ERROR_STOP=1", "-c",
        "INSERT INTO hydra_resource_reserved.launches (request_id, generation, assignment, state, boundary, occurrence, instance) "
        "SELECT g.request_id, g.generation, g.assignment, 'claimed', convert_to('fleet-boundary', 'UTF8'), "
        "convert_to('occ-lost-1', 'UTF8'), convert_to('pod-uid-lost-19', 'UTF8') "
        "FROM hydra_resource_reserved.recoverable_grants g "
        "JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
        "WHERE g.claimant = 19 AND g.assignment = 1 AND s.held;",
    ], env=lab.pg_env)
    # Synthetic claim on a disposable fixture, not a worker expected to
    # finish normally. The CLI's `claimed` reply is *not* a status read.
    def claimed_grant():
        [held] = [r for r in build_rows(lab) if r[6]]
        assert held[2] == 'pending' and held[4:8] == [81, 1, True, 19]
        assert held[9:12] == [b'pod-uid-lost-19'.hex(), None, None]
        return held

    live_claim = claimed_grant()
    assert live_claim[8] == 'claimed'
    assert subprocess.run([fleet.scheduler, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "wrong-pod-uid"], text=True, capture_output=True).returncode != 0
    assert claimed_grant() == live_claim
    assert run([fleet.scheduler, 'replan-unused-managed-warm-group', str(spot_cfg), spot_tid, '19']).strip() == 'claimed'
    after_unused = claimed_grant()
    assert after_unused == live_claim, after_unused[:11]
    print('H11: replan-unused returned claimed, kept exact launch, charge and identity, no quiet evidence.', flush=True)
    assert run([fleet.scheduler, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "pod-uid-lost-19"]).strip() == "retired-claimed"


def retry_after_loss(fleet: Fleet, burst: dict):
    lab = fleet.lab
    sched_b = fleet.cfg_files['lane-b-schedule.json']
    settle_burst(fleet, 'b', 'held', 'burst-b did not settle before burst-c')
    retry = DemoRun(fleet.gateway, 'b', 'burst-c', force=True)
    assert retry.run_id == 1002
    fleet.wait_transferred(retry.lane, retry.trigger_id)
    assert fleet.gateway("/api/v1/jobsets/demo/b", None)["jobset"]["latest"]["id"] == 1002
    burst["b"].replay()
    assert burst["b"].read()["id"] == 1001

    held_r = wait_for_grant(fleet, 'shared scheduler did not admit burst-c')
    claimant_r, req_id_r, gen_r, assign_r = held_r.split("|")
    fallback_r = "20" if claimant_r == "19" else "19"
    expected_op_r = "82" if fallback_r == "20" else "81"
    run([
        lab.psql, "service=managed", "-v", "ON_ERROR_STOP=1", "-c",
        f"INSERT INTO hydra_resource_reserved.launches (request_id, generation, assignment, state, boundary, occurrence, instance) "
        f"VALUES ({req_id_r}, {gen_r}, {assign_r}, 'claimed', convert_to('fleet-boundary', 'UTF8'), "
        f"convert_to('occ-lost-r', 'UTF8'), convert_to('pod-uid-lost-r', 'UTF8'));",
    ], env=lab.pg_env)
    lost_replanned = json.loads(
        run([fleet.scheduler, "replan-lost-managed-warm-group", str(sched_b), "burst-c", claimant_r, "pod-uid-lost-r", fallback_r])
    )
    assert lost_replanned == {"action": "replanned", "assignment": 1, "claimant": fallback_r, "operation": expected_op_r}, lost_replanned
    return req_id_r
