import socket
import subprocess
import sys
import time

from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .activation import wake_workers
from .entry import before_reconciliation
from .evaluation import require_fresh_evaluation
from .fleet import Fleet, Services
from .queue_snapshot import save_placements, submitted
from .runtime import Lab, run, schedule_command, wait_for


def scheduler_stop(fleet: Fleet, *, charged=False):
    lab = fleet.lab
    cmd = [sys.executable, lab.paths['scheduler_stop'], lab.psql, fleet.scheduler,
           str(fleet.cfg_files['shared-schedule.json']), fleet.reconciler,
           str(fleet.cfg_files['reconcile-b.json']), lab.service_file]
    if charged:
        cmd.append('charged')
    subprocess.run(cmd, check=True, timeout=85 if charged else 160)


def charged_lock_test(fleet: Fleet, services: Services, burst: dict):
    lab = fleet.lab
    # Both children have real pending placements. Seal the parents,
    # then exclude unrelated client pools from backend attribution.
    for r in burst.values():
        (lab.work / f"{r.lane}.nix.done").touch()
        require_fresh_evaluation(fleet, r)
        r.replay()
    for proc in [services.eval_a, services.eval_b, services.gateway]:
        proc.terminate()
        proc.wait(timeout=10)
    before = read_evidence(lab.read_rows)
    expected = {r.run_id: (lane, r.trigger_id) for lane, r in burst.items()}
    _, held = exact_evaluations(before, expected, None, prefixes='ab', prefix='prefix')
    grants = before['builds']
    assert not held and len(grants) == 2 and {g[7] for g in grants} == {19, 20}
    assert all(g[1:4] == [0, 'pending', g[4]] and g[5:7] == [0, True] and g[8:12] == [None] * 4
               for g in grants)
    scheduler_stop(fleet, charged=True)
    assert read_evidence(lab.read_rows) == before
    print('H5: both registrations, exact evaluations, citations and unclaimed charges unchanged', flush=True)


def schedule_burst(fleet: Fleet):
    lab = fleet.lab
    load = lab.options.load
    burst = {lane: DemoRun(fleet.gateway, lane, f"burst-{lane}", force=True) for lane in ("a", "b")}
    assert [burst[lane].run_id for lane in ("a", "b")] == [1, 1001]
    if lab.options.entry:
        before_reconciliation(fleet, burst)
    fleet.wait_transferred('a', 'burst-a')
    fleet.wait_transferred("b", "burst-b")

    if load:
        for i in range(2, 10):
            lane = "ab"[i % 2]
            tid = f"load-{i}"
            (lab.work / f"{lane}.nix").write_text(tid)
            DemoRun(fleet.gateway, lane, tid, force=True)
            fleet.wait_transferred(lane, tid)

    queue_samples = [submitted(lab)] if load else []

    def highs_open():
        try:
            with socket.create_connection(("localhost", fleet.highs_port), timeout=1):
                return True
        except OSError:
            return False

    wait_for(highs_open, "HiGHS planner did not listen")
    for batch in range(4 if load else 1):
        start = time.monotonic()
        print(f"Starting placement pass {batch + 1}", flush=True)
        result = run(schedule_command(fleet))
        print(f'Placement pass {batch + 1}: {time.monotonic() - start:.1f}s', result, flush=True)
        if load:
            queue_samples.append(submitted(lab))
    return burst, queue_samples


def settle_burst(fleet: Fleet, lane, where, message):
    lab = fleet.lab
    (lab.work / f'{lane}.nix.done').write_text('done\n')

    def settled():
        run([fleet.reconciler, str(lab.work / f'receipt-{lane}.json'), f'burst-{lane}'])
        sql = f'SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE {where};'
        return lab.service_rows('ledger_' + lane, sql) == '0'

    wait_for(settled, message, seconds=20)


def wait_for_grant(fleet: Fleet, message, *, exclude=None):
    # For the takeover the retry already owns a grant. Never count it as rescue.
    condition = '' if exclude is None else f' AND g.request_id <> {exclude}'
    sql = ("SELECT g.claimant::text || '|' || g.request_id::text || '|' || g.generation::text || '|' || g.assignment::text "
           "FROM hydra_resource_reserved.recoverable_grants g "
           "JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
           f"WHERE s.held{condition};")

    def schedule():
        result = subprocess.run(schedule_command(fleet), text=True, capture_output=True)
        if exclude is not None:
            assert 'unconfirmed grouped evaluator grant' not in result.stderr, result.stderr
        if result.returncode:
            raise RuntimeError(f'schedule-managed-warm-shared-group failed ({result.returncode}):'
                               f'\nstdout={result.stdout}\nstderr={result.stderr}')
        return fleet.lab.service_rows('managed', sql)

    return wait_for(schedule, message, seconds=20)


def held(lab: Lab):
    return lab.service_rows('managed', 'SELECT request_id, generation, operation '
                            'FROM hydra_resource_reserved.slot_grants WHERE held ORDER BY 1,2,3').splitlines()


def verify_cold_placements(fleet: Fleet, queue_samples):
    lab, install = fleet.lab, fleet.install
    load = lab.options.load
    wake_workers(fleet)
    # No second provisioning, roster writes, new history IDs or lost
    # reservations on reinstall, even with outstanding placements.
    before = held(lab)
    assert len(before) == len(install.qa["rule"]["placements"]) == (8 if load else 2), before
    live = lab.observe()
    assert install.initial_state == live
    assert lab.nix_cfg("installation", dict(install.desired, live=live, saved=install.record)) == install.record
    assert held(lab) == before

    if load:
        print("Eight cold workers woken with ten submissions:", before)
        save_placements(lab, queue_samples)
    return before
