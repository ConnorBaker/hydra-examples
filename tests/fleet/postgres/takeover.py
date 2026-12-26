import json
import os
import subprocess
import time
from dataclasses import replace
from urllib.request import Request, urlopen

from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluation import require_fresh_evaluation
from .evaluator_retirement import retire_evaluation, terminate_evaluator
from .fleet import Fleet, Services
from .runtime import run, wait_for
from .settlement_controls import reject_mutations
from .transfer_audit import check_transfer_audit
from .transition import compare_registration, require_registration_refusal
from .upgrade import switch_controller, verify_transition


def takeover(fleet: Fleet, services: Services, burst_start):
    lab = fleet.lab
    # 8. REAL killed-eval-a -> eval-b automatic in-flight takeover.
    print(f"Releasing burst-a after {time.monotonic() - burst_start:.1f}s of fixture activity", flush=True)
    (lab.work / "a.nix.done").write_text("done\n")
    wait_for(
        lambda: (
            run([fleet.reconciler, str((lab.work / 'receipt-a.json')), "burst-a"]),
            run([lab.psql, "service=ledger_a", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE request_id = 1 AND held;"], env=os.environ | {"PGSERVICEFILE": lab.service_file}).strip() == "0",
        )[1],
        "burst-a did not seal cleanly before evaluator loss test",
        seconds=20,
    )
    (lab.work / "a.nix.done").unlink()
    (lab.work / "a.nix.release").unlink()

    req_failover = Request(
        f"http://127.0.0.1:{fleet.gw_port}/api/v1/jobsets/demo/a/trigger",
        data=json.dumps({"triggerId": "eval-loss-1", "force": True}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req_failover, timeout=10) as resp:
        body_f = json.load(resp)
        assert resp.status == 202 and body_f["runId"] == 2, body_f

    def prefix_ingested():
        run([fleet.reconciler, "--visit-roster", str(fleet.cfg_files["reconcile-a.json"])])
        row = run(
            [lab.psql, "service=ledger_a", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.report_cursor WHERE request_id = 2 AND frontier >= 1 AND total IS NULL;"],
            env=os.environ | {"PGSERVICEFILE": lab.service_file},
        ).strip()
        return int(row) >= 1

    wait_for(prefix_ingested, "reconciler-a did not ingest unsealed prefix report from eval-a", seconds=20)
    death = terminate_evaluator(fleet, services.eval_a, 'a', 2)

    (lab.work / "a.nix.release").write_text("go\n")
    (lab.work / "a.nix.done").write_text("done\n")

    def auto_takeover_transferred():
        res = subprocess.run([fleet.reconciler, "--visit-roster", str(fleet.cfg_files["reconcile-a.json"])], text=True, capture_output=True)
        succ = run([lab.psql, "service=ledger_a", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.report_successors;"], env=os.environ | {"PGSERVICEFILE": lab.service_file}).strip()
        return int(succ) >= 1 and "transferred" in res.stdout

    wait_for(auto_takeover_transferred, "automatic selection did not take over killed eval-a onto eval-b", seconds=30)
    rescued_rows = int(run([lab.psql, "service=managed", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.recoverable_requests;"], env=os.environ | {"PGSERVICEFILE": lab.service_file}).strip())
    assert rescued_rows >= 3, rescued_rows
    return death


def verify_rescued_grant(fleet: Fleet, req_id_r, rec_profile):
    lab = fleet.lab
    def schedule_eval_loss():
        res = subprocess.run(
            [fleet.scheduler, "schedule-managed-warm-shared-group", str(fleet.cfg_files["shared-schedule.json"]), "--once"],
            text=True,
            capture_output=True,
        )
        assert "unconfirmed grouped evaluator grant" not in res.stderr, res.stderr
        if res.returncode != 0:
            raise RuntimeError(f"schedule-managed-warm-shared-group failed ({res.returncode}):\nstdout={res.stdout}\nstderr={res.stderr}")
        return run(
            [
                lab.psql,
                "service=managed",
                "-tAc",
                f"SELECT g.claimant::text || '|' || g.request_id::text || '|' || g.generation::text || '|' || g.assignment::text "
                f"FROM hydra_resource_reserved.recoverable_grants g "
                f"JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
                f"WHERE s.held AND g.request_id <> {req_id_r};",
            ],
            env=os.environ | {"PGSERVICEFILE": lab.service_file},
        ).strip()

    rescued_grant = wait_for(
        schedule_eval_loss,
        "shared scheduler did not grant rescued eval-loss-1 assignment-1 transfer",
        seconds=20,
    )
    assert rescued_grant, rescued_grant

    rec_eval_loss = subprocess.run(
        [lab.paths['issuer'], "--recover-published-from-cache", str(rec_profile), "eval-loss-1"],
        text=True,
        capture_output=True,
    )
    assert "unconfirmed grouped evaluator grant" not in rec_eval_loss.stderr, rec_eval_loss.stderr
    assert rec_eval_loss.returncode != 0 and "missing successful grouped realization receipt" in rec_eval_loss.stderr, rec_eval_loss.stderr


def restore_authority(fleet: Fleet):
    lab, install = fleet.lab, fleet.install
    # Distinguish a delivered child from terminal *evaluation* accounting.
    # Restore the first authority, admit a fresh request on the very same
    # lane, then re-visit the entire roster. No edits to completion tables.
    lab.spawn([lab.paths['evaluator'], "--serve-postgres", str(install.eval_cfg_paths[0]),
                                f"127.0.0.1:{install.eval_ports[0]}"], env=lab.evaluator_env)
    (lab.work / 'a.nix').write_text('after-loss')
    following = DemoRun(fleet.gateway, 'a', 'after-loss', force=True)
    assert following.run_id == 3
    # Only the installed group roster understands held assignment 1.
    following.replay()

    require_fresh_evaluation(fleet, following)
    expected = {1: ('a', 'burst-a'), 1001: ('b', 'burst-b'), 1002: ('b', 'burst-c'),
                2: ('a', 'eval-loss-1'), 3: ('a', 'after-loss')}
    for _ in range(len(expected)):
        run([fleet.reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-a.json'])])
    snapshot = read_evidence(lab.read_rows)
    selected, held_evaluations = exact_evaluations(snapshot, expected, 2, prefixes='ab', prefix='prefix')
    assert selected[3].endswith('-fleet-after-loss.drv')
    reject_mutations(snapshot, expected)
    return following, expected, snapshot, selected, held_evaluations


def accounting(fleet: Fleet, burst: dict, death):
    lab = fleet.lab
    following, expected, snapshot, selected, held_evaluations = restore_authority(fleet)
    visits = {}
    if lab.options.accounting:
        if lab.options.old_stream:
            visits = compare_registration(fleet, snapshot, held_evaluations, lab.paths['render_current'],
                                          lab.paths.get('next_visit'))
        if lab.options.upgrading:
            reconciler, scheduler = switch_controller(fleet, snapshot, held_evaluations,
                                                      lab.paths['upgrade_reconciler'], lab.paths['upgrade_scheduler'])
            fleet = replace(fleet, reconciler=reconciler, scheduler=scheduler)
        retire_evaluation(fleet, 'a', 2, 'eval-loss-1', death)
        for _ in range(3):
            run([fleet.reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-a.json'])])
        following.replay()
        actual, held_evaluations = exact_evaluations(read_evidence(lab.read_rows), expected, 2, prefixes='ab', prefix='prefix')
        assert actual == selected
        assert not held_evaluations, 'H8: released neither evaluator after selection and authority return'
        if lab.options.upgrading:
            verify_transition(fleet, burst)
        check_transfer_audit(fleet, 'a', 2, 'external-termination')
    progress = lab.observe("progress", services=str(fleet.restricted))
    assert progress.pop("directory") == {}
    assert all(rows and len(set(rows)) == len(rows) and all(len(d) == 64 for d in rows)
               for rows in progress.values()), {db: len(rows) for db, rows in progress.items()}
    if 'next_visit' in lab.paths:
        require_registration_refusal(visits)
    print('Verified examples/eks-fleet/config.nix outputs end-to-end against Hydra and PostgreSQL 18!')
