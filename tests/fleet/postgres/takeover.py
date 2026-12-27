import subprocess
import time

from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluation import reject_foreign_successor, require_fresh_evaluation, restart_evaluator, roster_command
from .evaluator_retirement import retire_evaluation, terminate_evaluator
from .fleet import Fleet, Services
from .placement import settle_burst, wait_for_grant
from .replanning import missing_receipt
from .runtime import run, wait_for
from .settlement_controls import reject_mutations
from .transfer_audit import check_transfer_audit


def takeover(fleet: Fleet, services: Services, burst_start):
    lab = fleet.lab
    # 8. REAL killed-eval-a -> eval-b automatic in-flight takeover.
    print(f"Releasing burst-a after {time.monotonic() - burst_start:.1f}s of fixture activity", flush=True)
    settle_burst(fleet, 'a', 'request_id = 1 AND held', 'burst-a did not seal cleanly before evaluator loss test')
    (lab.work / "a.nix.done").unlink()
    (lab.work / "a.nix.release").unlink()

    failover = DemoRun(fleet.gateway, 'a', 'eval-loss-1', force=True)
    assert failover.run_id == 2

    def prefix_ingested():
        run(roster_command(fleet, 'a'))
        row = lab.service_rows('ledger_a', 'SELECT count(*) FROM hydra_resource_reserved.report_cursor '
                               'WHERE request_id = 2 AND frontier >= 1 AND total IS NULL;')
        return int(row) >= 1

    wait_for(prefix_ingested, "reconciler-a did not ingest unsealed prefix report from eval-a", seconds=20)
    death = terminate_evaluator(fleet, services.eval_a, 'a', 2)

    (lab.work / "a.nix.release").write_text("go\n")
    (lab.work / "a.nix.done").write_text("done\n")

    def auto_takeover_transferred():
        res = subprocess.run(roster_command(fleet, 'a'), text=True, capture_output=True)
        succ = lab.service_rows('ledger_a', 'SELECT count(*) FROM hydra_resource_reserved.report_successors;')
        return int(succ) >= 1 and "transferred" in res.stdout

    wait_for(auto_takeover_transferred, "automatic selection did not take over killed eval-a onto eval-b", seconds=30)
    rescued_rows = int(lab.service_rows('managed', 'SELECT count(*) FROM hydra_resource_reserved.recoverable_requests;'))
    assert rescued_rows >= 3, rescued_rows
    return death


def verify_rescued_grant(fleet: Fleet, req_id_r, rec_profile):
    rescued_grant = wait_for_grant(fleet, 'shared scheduler did not grant rescued eval-loss-1 assignment-1 transfer',
                                   exclude=req_id_r)
    assert rescued_grant, rescued_grant
    error = missing_receipt(fleet.lab, rec_profile, 'eval-loss-1')
    assert 'unconfirmed grouped evaluator grant' not in error, error


def restore_authority(fleet: Fleet):
    lab = fleet.lab
    # Distinguish a delivered child from terminal *evaluation* accounting.
    # Restore the first authority, admit a fresh request on the very same
    # lane, then re-visit the entire roster. No edits to completion tables.
    restart_evaluator(fleet, 'a')
    (lab.work / 'a.nix').write_text('after-loss')
    following = DemoRun(fleet.gateway, 'a', 'after-loss', force=True)
    assert following.run_id == 3
    # Only the installed group roster understands held assignment 1.
    following.replay()

    require_fresh_evaluation(fleet, following)
    expected = {1: ('a', 'burst-a'), 1001: ('b', 'burst-b'), 1002: ('b', 'burst-c'),
                2: ('a', 'eval-loss-1'), 3: ('a', 'after-loss')}
    for _ in range(len(expected)):
        run(roster_command(fleet, 'a'))
    snapshot = read_evidence(lab.read_rows)
    selected, held_evaluations = exact_evaluations(snapshot, expected, 2, prefixes='ab', prefix='prefix')
    assert selected[3].endswith('-fleet-after-loss.drv')
    reject_mutations(snapshot, expected)
    return following, expected, snapshot, selected, held_evaluations


def accounting(fleet: Fleet, death):
    lab = fleet.lab
    following, expected, snapshot, selected, held_evaluations = restore_authority(fleet)
    if lab.options.accounting:
        assert held_evaluations == [(2, 0, 3), (2, 1, 4)]
        reject_foreign_successor(fleet, snapshot)
        retire_evaluation(fleet, 'a', 2, 'eval-loss-1', death)
        for _ in range(3):
            run(roster_command(fleet, 'a'))
        following.replay()
        actual, held_evaluations = exact_evaluations(read_evidence(lab.read_rows), expected, 2, prefixes='ab', prefix='prefix')
        assert actual == selected
        assert not held_evaluations, 'H8: released neither evaluator after selection and authority return'
        check_transfer_audit(fleet, 'a', 2, 'external-termination')
    progress = lab.observe("progress", services=str(fleet.restricted))
    assert progress.pop("directory") == {}
    assert all(rows and len(set(rows)) == len(rows) and all(len(d) == 64 for d in rows)
               for rows in progress.values()), {db: len(rows) for db, rows in progress.items()}
    print('Verified examples/eks-fleet/config.nix outputs end-to-end against Hydra and PostgreSQL 18!')
