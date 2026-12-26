import json
import os
import subprocess
import sys
from urllib.request import Request, urlopen

from settlement import _BUILDS

from .fleet import Fleet
from .placement import held
from .runtime import free_port, run, wait_for


def unused_fallback(fleet: Fleet, burst: dict, before):
    lab = fleet.lab
    # 5. Spot no-show -> retire unused & replan onto On-Demand at assignment 1!
    def assignment(lane):
        inspect = run(['bash', lab.paths["inspect"], lane, burst[lane].trigger_id],
                      env=os.environ | {'PGSERVICEFILE': lab.service_file})
        record = json.loads(inspect)
        assert record['invocation'] == str(burst[lane].run_id) and record['state'] == 'pending'
        return record

    def preflight(snapshot, fallback, denial=None):
        grant = next(g for g in snapshot['assignments'] if g['held'])
        command = [sys.executable, lab.paths["replan"], 'inspect', 'unused', snapshot['lane'], snapshot['trigger'],
                   grant['claimant'], grant['operation'], "", fallback]
        result = subprocess.run(command, input=json.dumps(snapshot), capture_output=True, text=True, timeout=10)
        if denial:
            assert result.returncode and denial in result.stderr and not result.stdout, result
        else:
            assert not result.returncode and int(result.stdout) == grant['assignment'] + 1, result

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


def worker_controls(fleet: Fleet):
    lab, install = fleet.lab, fleet.install
    # 6. Validate config.nix's workerConfig (S3 custody + staging cache) & recoveryConfig!
    bad_exec = lab.work / "bad-worker-exec"
    bad_exec.mkdir(exist_ok=True)
    bad_worker_cfg = lab.work / "worker-bad-pub.json"
    bad_worker_cfg.write_text(json.dumps(lab.nix_cfg("workerConfig", {
        "receiptA": install.receipt_a, "claimant": "19", "cacheBucket": "hydra-fleet-cache", "region": "us-east-2",
        "signingKeyPath": str(lab.work / "missing-signing-key"), "serviceFile": lab.service_file,
        "host": "127.0.0.1", "port": free_port(), "directory": str(bad_exec),
        "advertisedDerivationCaches": {"builder": "http://staging-cache.hydra-fleet.svc.cluster.local:8081"},
        "compression": "none",
    })))
    bad_worker = subprocess.run(
        [lab.paths['worker_pod'], str(bad_worker_cfg)],
        env=os.environ | {"HYDRA_WORKER_INSTANCE": "pod-uid-fail-closed-check"},
        text=True, capture_output=True,
    )
    assert bad_worker.returncode != 0 and "unexpected" not in bad_worker.stderr, bad_worker.stderr

    rec_dir = lab.work / "recovery-dir"
    rec_dir.mkdir(exist_ok=True)
    rec_profile = lab.work / "recovery-profile.json"
    rec_profile.write_text(json.dumps(lab.nix_cfg("recoveryConfig", {
        "receipt": install.receipt_a, "cacheBucket": "hydra-fleet-cache", "region": "us-east-2",
        "trustedPublicKey": "hydra-test-1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        "directory": str(rec_dir.resolve()),
    })))
    rec_check = subprocess.run([lab.paths['issuer'], "--recover-published-from-cache", str(rec_profile), "burst-a"], text=True, capture_output=True)
    assert rec_check.returncode != 0 and "missing successful grouped realization receipt" in rec_check.stderr, rec_check.stderr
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
    ], env=os.environ | {"PGSERVICEFILE": lab.service_file})
    # Synthetic claim on a disposable fixture, not a worker expected to
    # finish normally. The CLI's `claimed` reply is *not* a status read.
    def claimed_grant():
        rows = [json.loads(line) for line in lab.read_rows('managed', _BUILDS).splitlines()]
        [held] = [r for r in rows if r[6]]
        assert held[2] == 'pending' and held[4:8] == [81, 1, True, 19]
        assert held[9:12] == [b'pod-uid-lost-19'.hex(), None, None]
        return held

    live_claim = claimed_grant()
    assert live_claim[8] == 'claimed'
    assert subprocess.run([fleet.scheduler, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "wrong-pod-uid"], text=True, capture_output=True).returncode != 0
    assert claimed_grant() == live_claim
    assert run([fleet.scheduler, 'replan-unused-managed-warm-group', str(spot_cfg), spot_tid, '19']).strip() == 'claimed'
    after_unused = claimed_grant()
    if lab.options.old_stream:
        assert after_unused == [*live_claim[:8], 'retired-claimed', *live_claim[9:]], after_unused[:11]
        print('H11 legacy control: same unflagged command fenced the earlier claim', flush=True)
    else:
        assert after_unused == live_claim, after_unused[:11]
        print('H11: replan-unused returned claimed, kept exact launch, charge and identity, no quiet evidence.', flush=True)
    assert run([fleet.scheduler, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "pod-uid-lost-19"]).strip() == "retired-claimed"


def retry_after_loss(fleet: Fleet, burst: dict):
    lab = fleet.lab
    sched_b = fleet.cfg_files['lane-b-schedule.json']
    (lab.work / "b.nix.done").write_text("done\n")
    wait_for(
        lambda: (
            run([fleet.reconciler, str((lab.work / 'receipt-b.json')), "burst-b"]),
            run([lab.psql, "service=ledger_b", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE held;"], env=os.environ | {"PGSERVICEFILE": lab.service_file}).strip() == "0",
        )[1],
        "burst-b did not settle before burst-c",
        seconds=20,
    )
    req_c = Request(
        f"http://127.0.0.1:{fleet.gw_port}/api/v1/jobsets/demo/b/trigger",
        data=json.dumps({"triggerId": "burst-c", "force": True}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req_c, timeout=10) as resp:
        assert resp.status == 202
    fleet.wait_transferred("b", "burst-c")
    assert fleet.gateway("/api/v1/jobsets/demo/b", None)["jobset"]["latest"]["id"] == 1002
    burst["b"].replay()
    assert burst["b"].read()["id"] == 1001

    def schedule_c():
        run([fleet.scheduler, "schedule-managed-warm-shared-group", str(fleet.cfg_files["shared-schedule.json"]), "--once"])
        return run(
            [
                lab.psql, "service=managed", "-tAc",
                "SELECT g.claimant::text || '|' || g.request_id::text || '|' || g.generation::text || '|' || g.assignment::text "
                "FROM hydra_resource_reserved.recoverable_grants g "
                "JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
                "WHERE s.held;",
            ],
            env=os.environ | {"PGSERVICEFILE": lab.service_file},
        ).strip()

    held_r = wait_for(schedule_c, "shared scheduler did not admit burst-c", seconds=20)
    claimant_r, req_id_r, gen_r, assign_r = held_r.split("|")
    fallback_r = "20" if claimant_r == "19" else "19"
    expected_op_r = "82" if fallback_r == "20" else "81"
    run([
        lab.psql, "service=managed", "-v", "ON_ERROR_STOP=1", "-c",
        f"INSERT INTO hydra_resource_reserved.launches (request_id, generation, assignment, state, boundary, occurrence, instance) "
        f"VALUES ({req_id_r}, {gen_r}, {assign_r}, 'claimed', convert_to('fleet-boundary', 'UTF8'), "
        f"convert_to('occ-lost-r', 'UTF8'), convert_to('pod-uid-lost-r', 'UTF8'));",
    ], env=os.environ | {"PGSERVICEFILE": lab.service_file})
    lost_replanned = json.loads(
        run([fleet.scheduler, "replan-lost-managed-warm-group", str(sched_b), "burst-c", claimant_r, "pod-uid-lost-r", fallback_r])
    )
    assert lost_replanned == {"action": "replanned", "assignment": 1, "claimant": fallback_r, "operation": expected_op_r}, lost_replanned
    return req_id_r
