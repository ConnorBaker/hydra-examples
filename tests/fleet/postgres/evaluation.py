import socket
import subprocess

from settlement import read_evidence

from .fleet import Fleet
from .runtime import wait_for


# Use the same PostgreSQL observation after both
# takeover directions. See pinned lean-tests/gateways/GroupedSuccessorPoll.
def require_fresh_evaluation(fleet: Fleet, following, *, held_transfer=None, on_visit=None, shared=False):
    install = fleet.install
    lab = fleet.lab
    lane, rid = following.lane, following.run_id
    roster = [fleet.reconciler, '--visit-roster', str(fleet.cfg_files[f'reconcile-{lane}.json'])]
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
