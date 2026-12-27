import json
import socket
import subprocess

from settlement import read_evidence

from .fleet import Fleet
from .runtime import run, wait_for

FOREIGN_JOURNAL = 'hydra-journal-v1:' + 'f' * 64


def restart_evaluator(fleet: Fleet, lane):
    lab, install = fleet.lab, fleet.install
    i = 'ab'.index(lane)
    return lab.spawn([lab.paths['evaluator'], '--serve-postgres', str(install.eval_cfg_paths[i]),
                      f'127.0.0.1:{install.eval_ports[i]}'], env=lab.evaluator_env)


def roster_command(fleet: Fleet, lane):
    return [fleet.reconciler, '--visit-roster', str(fleet.cfg_files[f'reconcile-{lane}.json'])]


def wait_for_roster_row(fleet: Fleet, lane, sql, expected, message, *, seconds=30):
    roster = roster_command(fleet, lane)

    def committed():
        run(roster)
        return fleet.lab.read_rows('ledger_' + lane, sql).strip() == expected

    wait_for(committed, message, seconds=seconds)


def wait_for_prefix(fleet: Fleet, job, message):
    # Exactly the unrelated prefix, still unsealed, on this invocation.
    sql = f'SELECT frontier,total FROM hydra_resource_reserved.report_cursor WHERE request_id={job.run_id}'
    wait_for_roster_row(fleet, job.lane, sql, '1|', message)


def wait_for_delivery(fleet: Fleet, lane, message, *, seconds=30):
    sql = 'SELECT count(*) FROM hydra_resource_reserved.successor_delivery'
    wait_for_roster_row(fleet, lane, sql, '1', message, seconds=seconds)


def change_polling(fleet: Fleet, *, output=None, **changes):
    # Change only this poller's policy, not the installed registration.
    path = fleet.cfg_files['reconcile-b.json']
    cfg = json.loads(path.read_text())
    policy = cfg['managedSuccessorPolicy']
    assert policy == dict(repair=True, autoSelect=True, autoSettle=False)
    policy.update(changes)
    target = path if output is None else fleet.lab.work / output
    target.write_text(json.dumps(cfg))
    return target


def refused_original(run_id):
    return f'hydra-scheduler: held evaluation {run_id}:0:3: no such thing (error code: 111, connection refused)'


def reject_foreign_successor(fleet: Fleet, before):
    # A valid but different recovery identity cannot reopen either installed
    # roster. A refused visit must not advance either cursor or change a hold.
    lab = fleet.lab
    assert FOREIGN_JOURNAL not in fleet.install.authorities

    def cursors():
        sql = """SELECT json_build_array(
            (SELECT row_to_json(t) FROM hydra_resource_reserved.trigger_cursor t),
            (SELECT row_to_json(h) FROM hydra_resource_reserved.held_cursor h))"""
        both = [json.loads(lab.read_rows('ledger_' + lane, sql)) for lane in 'ab']
        assert all(c and 'revision' in c and 'marker' in c for pair in both for c in pair)
        return both

    prior = cursors()
    for lane in 'ab':
        changed = json.loads(fleet.cfg_files[f'reconcile-{lane}.json'].read_text())
        changed['managedSuccessor']['authority'] = FOREIGN_JOURNAL
        path = lab.write_json(f'changed-{lane}.json', changed)
        reply = subprocess.run([fleet.reconciler, '--visit-roster', str(path)], text=True, capture_output=True, timeout=12)
        assert reply.returncode == 1 and not reply.stdout and 'missing or malformed cursor' in reply.stderr, reply
        assert cursors() == prior and read_evidence(lab.read_rows) == before


# Use the same PostgreSQL observation after both
# takeover directions. See pinned lean-tests/gateways/GroupedSuccessorPoll.
def require_fresh_evaluation(fleet: Fleet, following, *, held_transfer=None, on_visit=None, shared=False):
    install = fleet.install
    lab = fleet.lab
    lane, rid = following.lane, following.run_id
    roster = roster_command(fleet, lane)
    gap = False

    def settled():
        nonlocal gap
        result = subprocess.run(roster, text=True, capture_output=True, timeout=12)
        if on_visit:
            on_visit(result)
        if result.returncode:
            # A bounded scan can include only the two prior holds before
            # the first Start. No generic retry for a reservation refusal.
            message = result.stderr.strip()
            missing = 'uncaught exception: visit failed (advanced): failed managed report lookup'
            refused = ('uncaught exception: visit failed (advanced): PostgreSQL query failed '
                       '(SQLSTATE P0001): ineligible predecessor or occupied operation')
            assert (not gap and result.returncode == 1 and result.stdout.strip() == f'invocation {rid} advanced'
                    and (message == missing or (held_transfer is not None and message == refused))), (
                        result.returncode, result.stdout, result.stderr[-400:])
            if held_transfer is not None:
                # Both earlier holds must still exist, B must be listening,
                # and 1002 must have exactly one grant and nothing else. In
                # particular no Start on either journal or successor ticket.
                assert lane == 'b' and rid == 1002
                with socket.create_connection(('127.0.0.1', install.eval_ports[1]), timeout=2):
                    pass
                now = read_evidence(lab.read_rows)
                b = now['lanes']['b']
                assert b['runs'].pop()[:2] == [rid, following.trigger_id]
                new = b['ledger'].pop()
                assert new[:11] == [rid, 0, 'pending', 3, 3, 0, True, None, None, None, False] and not new[12]
                assert now == held_transfer, 'prior transfer changed, or new journal, ticket, child or placement'
                assert not lab.read_rows('ledger_b', f'SELECT 1 FROM hydra_resource_reserved.report_cursor WHERE request_id={rid}')
                print('H8 pre-Start: B listening, both older holds unchanged, new grant alone, no cursor:', message, flush=True)
            else:
                assert not lab.read_rows('journal_' + ('a' if shared else lane),
                                     f'SELECT 1 FROM hydra_evaluation_journal.attempts WHERE invocation={rid}')
            gap = True
            return False
        state = lab.read_rows('ledger_' + lane,
                          f'SELECT state FROM hydra_resource_reserved.recoverable_requests WHERE request_id={rid}')
        return state.strip() == 'succeeded'

    wait_for(settled, 'new ordinary request after evaluator return did not settle')
    return gap
