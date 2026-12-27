import json
import subprocess

from rescue import rescue_source
from runner import DemoRun
from settlement import (
    exact_authorization,
    exact_evaluations,
    exact_producer,
    read_evidence,
)

from .evaluation import refused_original
from .evaluator_retirement import retire_evaluation, terminate_evaluator
from .fleet import Fleet, Services
from .runtime import run, wait_for


# Independent, fresh held-prefix fixtures. Real two-worker Iets and
# journals. No .drv writes or build claims here: see the VM for that gate.
def parallel_transfer(fleet: Fleet, services: Services, request, scenario):
    install = fleet.install
    lab = fleet.lab
    assert scenario in ('match', 'mismatch', 'unmatched', 'conflict')
    changed = scenario in ('mismatch', 'conflict')
    absent = scenario in ('unmatched', 'conflict')
    src = lab.work / 'b.nix'
    slow = lab.work / 'slow'
    selected = lab.work / 'common.nix'
    selected.write_text('{ ci.job = derivation { name = "parallel-selected"; system = "x86_64-linux"; '
                        'builder = "/bin/sh"; args = ["-c" "true"]; }; }')
    same = rescue_source(selected).replace('/tmp/slow-eval-a', str(slow))
    if absent:
        # A real sealed evaluation with the retained bytes but no ci.job.
        # Use the same input for both producers, not a failed import.
        same = same.replace('inherit (orig.ci) job;', 'other = orig.ci.job;')
    final = 'other' if absent else 'job'
    src.write_text(same)
    # Evaluate the control before triggering a producer. Both jobs must
    # be present in order and contain no volatile stats on either path.
    def run_iets():
        raw = run([lab.paths['producer'], 'eval-jobs', *install.sources['b']['evaluationArgs'], str(src)])
        rows = raw.splitlines(keepends=True)
        assert [json.loads(row)['attrPath'] for row in rows] == [['ci', 'a_prefix'], ['ci', final]]
        assert all('stats' not in json.loads(row) for row in rows)
        return [[i, line.encode().hex()] for i, line in enumerate(rows)]

    control = run_iets()
    slow.touch()
    loss = DemoRun(request, 'b', 'parallel-loss', force=True)
    assert loss.run_id == 1001
    roster = [fleet.reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-b.json'])]

    def started():
        run(roster)
        return lab.read_rows('ledger_b', '''SELECT frontier,total FROM hydra_resource_reserved.report_cursor
          WHERE request_id=1001''').strip() == '1|'

    wait_for(started, 'parallel first report did not commit while second job pending')
    initial = read_evidence(lab.read_rows)
    [first] = initial['lanes']['b']['attempts']
    assert first[3:6] == [1, None, control[:1]] and not initial['children']
    assert not initial['builds'] and not initial['lanes']['a']['attempts']
    death = terminate_evaluator(fleet, services.eval_b, 'b', loss.run_id)
    slow.unlink()
    if changed:
        src.write_text(same.replace('hydra-fleet-a-prefix', 'changed-first-report'))
    repeat = run_iets()
    assert repeat[1] == control[1] and (repeat[0] == control[0]) == (not changed)
    print('H3:', scenario, 'changed prefix:', changed, 'same second report:', final, flush=True)

    # A sealed journal without the job stays unselected. A different prefix
    # is a hard refusal even after release. Neither creates a ticket.
    unselected = 'invalid successor prefix' if changed else 'pending'
    first_visit = True

    def check_visit(reply, expected, *, handoff=False):
        head = f'invocation {loss.run_id} advanced'
        errors = reply.stderr.splitlines()
        # Only the first handoff can observe the stopped evaluator, log the
        # original refusal, then report the result of the replacement visit.
        if handoff and errors[:1] == [refused_original(loss.run_id)]:
            errors = errors[1:]
        if expected == 'invalid successor prefix':
            assert (reply.returncode, reply.stdout.splitlines(), errors) == (
                1, [head], ['uncaught exception: visit failed (advanced): invalid successor prefix']), reply
        else:
            assert not reply.returncode and not errors and reply.stdout.splitlines() == [head, expected], reply

    def advance():
        nonlocal first_visit
        reply = subprocess.run(roster, text=True, capture_output=True, timeout=20)
        handoff, first_visit = first_visit, False
        if changed or absent:
            if changed and not reply.returncode:
                # The replacement may not have produced its prefix yet.
                check_visit(reply, 'pending', handoff=handoff)
                return False
            check_visit(reply, unselected, handoff=handoff)
            return lab.read_rows('journal_a', 'SELECT next_ordinal FROM hydra_evaluation_journal.attempts '
                                 'WHERE invocation=1001 AND number=1 AND outcome IS NOT NULL').strip() == '2'
        delivered = lab.read_rows('ledger_b', 'SELECT child FROM hydra_resource_reserved.successor_delivery').strip()
        check_visit(reply, 'transferred' if delivered else 'pending', handoff=handoff)
        return bool(delivered)

    wait_for(advance, 'parallel successor did not deliver or finish the unselected journal', seconds=45)
    loss.replay()
    snapshot = read_evidence(lab.read_rows)
    assert snapshot['lanes']['b']['attempts'] == [first]
    [other] = snapshot['lanes']['a']['attempts']
    assert other[:2] == [1001, 1] and other[5] == repeat
    if changed or absent:
        assert other[3:5] == [2, b'"completed"'.hex()]
        [transfer] = snapshot['lanes']['b']['successors']
        assert transfer[:4] == [1001, 0, 3, 4] and transfer[5:7] == [None, None]
        assert not snapshot['children'] and not snapshot['builds']
        # No selection ticket to cross-check here. Decode the transfer itself;
        # compare it to the actual source run, policy, grants and retained bytes.
        [registered] = snapshot['lanes']['b']['runs']
        original, replacement = snapshot['lanes']['b']['ledger']
        assert original[5] == 0 and replacement[5] == 1
        exact_producer(original, registered, *first[6:])
        exact_producer(replacement, registered, *other[6:])
        binding = transfer[14]
        policy, (trigger, (descriptors, frozen)) = binding['transfer'][1]
        assert frozen == [[0, bytes.fromhex(control[0][1]).decode()]], ('frozen', str(frozen)[:78])
        exact_authorization(dict(binding, policy=policy, trigger=trigger, descriptors=descriptors), registered, frozen)
        assert original[-1] == [[0, ['ci', 'a_prefix'], control[0][1]]] and not replacement[-1]
        assert not lab.read_rows('ledger_b', 'SELECT 1 FROM hydra_resource_reserved.successor_selection')
        holds = [(r[2], r[4], r[6]) for r in snapshot['lanes']['b']['ledger']]
        assert holds == [('pending', 3, True), ('pending', 4, True)], holds
        for _ in range(2):
            assert advance() and read_evidence(lab.read_rows) == snapshot
        # Isolate the polling option without a ticket. It must not turn a
        # missing selection into a ticket or infer that the original died.
        extra = lab.work / 'auto-settle-b.json'
        cfg = json.loads(fleet.cfg_files['reconcile-b.json'].read_text())
        policy = cfg['managedSuccessorPolicy']
        assert policy == dict(repair=True, autoSelect=True, autoSettle=False)
        policy['autoSettle'] = True
        extra.write_text(json.dumps(cfg))
        for _ in range(2):
            check = subprocess.run([fleet.reconciler, '--visit-roster', str(extra)],
                                   text=True, capture_output=True, timeout=20)
            check_visit(check, unselected)
            assert read_evidence(lab.read_rows) == snapshot, 'opt-in changed an unselected transfer'
            assert not lab.read_rows('ledger_b', 'SELECT 1 FROM hydra_resource_reserved.predecessor_retirements')
        print('H8:', scenario, 'two opt-in visits; no ticket or release', flush=True)
        if absent:
            # A failed run may release capacity even after refused selection.
            # Never infer prefix equality or delivery from that release.
            if changed:
                print('H3: invalid prefix rejected three times; no requested job on either side', flush=True)
            state = loss.read()
            assert (state['status'], state['evaluation']['status'], state['builds']) == ('pending', 'succeeded', [])
            print('H8: unmatched, completed, no child. Pre-settlement:', holds, flush=True)
            settled = retire_evaluation(fleet, 'b', 1001, loss.trigger_id, death, no_job=True)
            assert not settled['builds'] and not settled['children']
            assert not lab.read_rows('ledger_b', 'SELECT 1 FROM hydra_resource_reserved.successor_selection')
            assert settled['lanes']['b']['attempts'] == [first] and settled['lanes']['a']['attempts'] == [other]
            for _ in range(2):
                result = subprocess.run(roster, text=True, capture_output=True, timeout=20)
                loss.replay()
                after = loss.read()
                print('H8 after unmatched retirement:', result.returncode, result.stderr[-190:],
                      after['status'], after['evaluation']['status'], after['builds'], flush=True)
                assert read_evidence(lab.read_rows) == settled
                check_visit(result, unselected)
                assert not after['builds']
                assert (after['status'], after['evaluation']['status']) == ('failed', 'succeeded')
            return
        response = subprocess.run([fleet.reconciler, '--settle-grouped-successor', str(lab.work / 'succ-b.json'),
                                   loss.trigger_id], capture_output=True, text=True, timeout=25)
        assert response.returncode == 1 and 'selection ticket is required' in response.stderr
        assert read_evidence(lab.read_rows) == snapshot
        assert loss.read()['status'] != 'succeeded'
        print('H3: rejected changed prefix three times, no ticket, child or execution; held, not a recovery', flush=True)
        return
    expected = {1001: ('b', loss.trigger_id)}
    chosen, held = exact_evaluations(snapshot, expected, 1001)
    assert len(held) == 2 and chosen[1001] == json.loads(bytes.fromhex(control[1][1]))['drvPath']
    retire_evaluation(fleet, 'b', 1001, loss.trigger_id, death)
    assert exact_evaluations(read_evidence(lab.read_rows), expected, 1001) == (chosen, [])
    loss.replay()
    print('H3: two Iets workers, identical prefix, one delivered child and no remaining evaluator holds', flush=True)
