import json
import os
import subprocess
import time

from late_report import exact_late_seal
from runner import SELECTION, DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluator_retirement import retire_evaluation
from .fleet import Fleet, Services
from .runtime import run, wait_for
from .transfer_audit import check_transfer_audit

# Included only by the disposable PostgreSQL check. Real packaged services
# and TLS; the barrier producer substitutes for Iets and no builder runs.

def late_evaluator(fleet: Fleet, services: Services, request):
    lab = fleet.lab
    import signal

    def ledger(sql):
        return lab.read_rows('ledger_b', 'SET search_path=hydra_resource_reserved; ' + sql).strip()

    def visit():
        return run([fleet.reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-b.json'])]).strip()

    # Both versions emit the exact same unrelated prefix. Keep only the
    # original behind its own barrier until the new selection is delivered.
    delayed = lab.work / 'b.nix.late'
    delayed.mkdir()
    (delayed / 'b.nix').write_text('stale-original')
    (lab.work / 'b.nix').write_text('accepted-successor')
    marker = lab.work / 'b.nix.delay'
    marker.touch()
    (lab.work / 'b.nix.done').touch()
    loss = DemoRun(request, 'b', 'late-return', force=True)
    assert loss.run_id == 1001

    def started():
        visit()
        return ledger('SELECT frontier,total FROM report_cursor WHERE request_id=1001') == '1|'

    wait_for(started, 'original B prefix did not commit')
    marker.unlink()
    initial = read_evidence(lab.read_rows)
    assert initial['children'] == [] and initial['lanes']['a']['attempts'] == []
    for _ in range(2):
        visit()
        assert read_evidence(lab.read_rows) == initial, 'working original was superseded'

    def transferred():
        visit()
        return ledger('SELECT count(*) FROM successor_delivery') == '1'

    def visible(stage):
        state = loss.read()
        [build] = state['builds']
        assert state['status'] == build['status'] == 'pending' and not build.get('reportedPath'), (stage, state)
        assert state['evaluation']['status'] == 'succeeded', (stage, state['evaluation'])
        assert build['selection'] == SELECTION and build['derivationPath'] == selected[1001], (stage, build)
        print('Gateway preserved accepted selection:', stage, build['derivationPath'], flush=True)

    # Stop only this test's evaluator, not PostgreSQL or the producer. A
    # reachable, stalled peer is not termination evidence. SIGCONT even
    # on assertion failure so the driver's ordinary cleanup can reap it.
    services.eval_b.send_signal(signal.SIGSTOP)
    try:
        pid, status = os.waitpid(services.eval_b.pid, os.WUNTRACED)
        assert pid == services.eval_b.pid and os.WIFSTOPPED(status)
        start = time.monotonic()
        wait_for(transferred, 'no delivery with original process stopped', seconds=50)
        retained = read_evidence(lab.read_rows)
        selected, charges = exact_evaluations(retained, {1001: ('b', loss.trigger_id)}, 1001,
                                               prefixes='ab', prefix='prefix')
        assert selected[1001].endswith('-fleet-accepted-successor.drv')
        assert retained['lanes']['b']['attempts'] == initial['lanes']['b']['attempts']
        print(f'H8: B stopped, not dead. A delivered in {time.monotonic()-start:.2f}s, charges {charges}', flush=True)
        visible('original paused')
        refusal = subprocess.run([fleet.reconciler, '--retire-grouped-predecessor', str(lab.work / 'succ-b.json'),
                                  loss.trigger_id, '--predecessor-quiescent'], text=True, capture_output=True, timeout=25)
        assert refusal.returncode == 1 and 'predecessor journal unreachable' in refusal.stderr, refusal.stderr[-360:]
        assert read_evidence(lab.read_rows) == retained
    finally:
        services.eval_b.send_signal(signal.SIGCONT)
        for suffix in ['release', 'done']:
            (delayed / ('b.nix.' + suffix)).touch()

    def sealed():
        return lab.read_rows('journal_b', 'SELECT next_ordinal FROM hydra_evaluation_journal.attempts '
                         'WHERE invocation=1001 AND number=0 AND outcome IS NOT NULL').strip() == '2'

    wait_for(sealed, 'original evaluator did not seal its late attempt')
    assert services.eval_b.poll() is None
    late = read_evidence(lab.read_rows)
    def check(snapshot):
        exact_late_seal(retained, snapshot, 'b', loss.run_id, accepted=selected[loss.run_id],
                        conflict='/nix/store/' + '1' * 32 + '-fleet-stale-original.drv')

    check(late)
    # Fault the readback, never the database. A changed prefix, copying
    # the winner's suffix instead of a conflicting report, a second child
    # and releasing a held predecessor must each be noticed separately.
    from copy import deepcopy
    for change in ('prefix', 'same suffix', 'duplicated child', 'charge'):
        changed = deepcopy(late)
        rows = changed['lanes']['b']['attempts'][0][5]
        if change == 'prefix':
            rows[0][1] = '20' + rows[0][1]
        elif change == 'same suffix':
            rows[1] = late['lanes']['a']['attempts'][0][5][1]
        elif change == 'duplicated child':
            changed['children'].append(late['children'][0])
        else:
            changed['lanes']['b']['ledger'][0][6] = False
        try:
            check(changed)
        except AssertionError:
            continue
        raise AssertionError('late report comparison ignored: ' + change)
    print('Rejected four altered late-return observations', flush=True)
    loss.replay()
    visible('conflicting seal')
    for _ in range(2):
        visit()
        assert read_evidence(lab.read_rows) == late, 'revisit changed selection or accounting after late seal'
    # Same standalone successor config used for the two DDL commands.
    # Check real commands: repairing delivery is not releasing capacity.
    for _ in range(2):
        response = run([fleet.reconciler, '--repair-grouped-successor', str(lab.work / 'succ-b.json'), loss.trigger_id])
        assert response.strip() == f"repaired {late['children'][0][0]} 0", response
        assert read_evidence(lab.read_rows) == late, 'repair changed an already delivered selection'
    visible('two delivery repairs')
    print('H8: conflicting terminal seal on B; exact ticket, one child and accounting unchanged through two repairs',
          flush=True)

    # Does the actual scheduler use the accepted child or re-read the late
    # attempt for assignment 0? Compare both the grant and the public read.
    schedule = [fleet.scheduler, 'schedule-managed-warm-shared-group', str(fleet.cfg_files['shared-schedule.json']), '--once']
    run(schedule)
    current = read_evidence(lab.read_rows)
    assert current['children'] == late['children'] and current['lanes'] == late['lanes']
    [grant] = [row for row in current['builds'] if row[6]]
    assert grant[:4] == [late['children'][0][0], 0, 'pending', grant[4]] and grant[5] == 0
    assert grant[8:12] == [None] * 4 and grant[12].startswith('hydra-realization:1:')
    assert json.loads(grant[12].removeprefix('hydra-realization:1:'))['derivationPath'] == selected[1001]
    run(schedule)
    visible('two placement passes')
    loss.replay()
    assert read_evidence(lab.read_rows) == current, 'changed selection, assignment or charge on repeat'
    print('H8: one stable placement of the accepted derivation; no executor in this check', flush=True)
    retire_evaluation(fleet, 'b', 1001, loss.trigger_id)
    loss.replay()
    visible('both producers released')
    check_transfer_audit(fleet, 'b', 1001, 'journal-quiescent')
