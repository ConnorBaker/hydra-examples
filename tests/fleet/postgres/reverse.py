import json
import socket
import subprocess

from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluation import require_fresh_evaluation
from .evaluator_retirement import retire_evaluation, terminate_evaluator
from .fleet import Fleet, Services
from .runtime import Lab, run, wait_for


# B's original delivered grant and replacement both remain charged unless
# a control explicitly settles them. No scheduler, worker or database edits.
def held_position(lab: Lab):
    # Decode only the public numeric suffix, never reuse a cursor to write.
    [row] = lab.read_rows('ledger_b', """SELECT revision,convert_from(marker,'UTF8')
        FROM hydra_resource_reserved.held_cursor""").splitlines()
    revision, token = row.split('|')
    _, request, generation, operation, through = token.split(':')
    return tuple(map(int, (revision, request, generation, operation, through)))


def change_polling(fleet: Fleet, **changes):
    # Change only this poller's policy, not the installed registration.
    path = fleet.cfg_files['reconcile-b.json']
    cfg = json.loads(path.read_text())
    policy = cfg['managedSuccessorPolicy']
    assert policy == dict(repair=True, autoSelect=True, autoSettle=False)
    policy.update(changes)
    path.write_text(json.dumps(cfg))


def split_release(fleet: Fleet, transfer, death, roster):
    lab = fleet.lab
    # Leave the original charged until *after* B delivers unrelated new
    # work. In every variant check the whole delivery again after release.
    from copy import deepcopy
    assert death[:3] == ('b', 1001, 3)

    def issue(action, *args):
        p = subprocess.run([fleet.reconciler, '--' + action, str(lab.work / 'succ-b.json'), 'attached-loss', *args],
                           text=True, capture_output=True, timeout=25, check=True)
        return json.loads(p.stdout)

    before = deepcopy(transfer)
    first, successor = before['lanes']['b']['ledger']
    early = lab.options.reverse == 'auto-settle'
    assert first[4:7] == [3, 0, True] and successor[4:7] == [4, 1, not early]
    first[2] = successor[2] = 'succeeded'
    successor[6] = False
    target = dict(request='1001', generation='0')
    if lab.options.reverse == 'auto-repair':
        change_polling(fleet, autoSettle=True)
    if early or lab.options.reverse == 'auto-repair':
        for _ in range(3):
            run(roster)
            assert read_evidence(lab.read_rows) == before, 'opt-in must release only the successor'
            assert not lab.read_rows('ledger_b', 'SELECT 1 FROM hydra_resource_reserved.predecessor_retirements')
        print('H8:', lab.options.reverse, 'three visits: delivered successor released, predecessor still held', flush=True)
    for release in (lab.options.reverse == 'interleaved', False):
        reply = issue('settle-grouped-successor')
        assert reply.pop('decision') and reply == dict(target, status='settled', operation='4', released=release)
        assert read_evidence(lab.read_rows) == before

    def finish():
        after = read_evidence(lab.read_rows)
        pred, succ, new = after['lanes']['b']['ledger']
        assert (pred, succ) == (first, successor)
        assert new[:7] == [1002, 0, 'succeeded', 3, 3, 0, False]
        assert after['lanes']['b']['successors'] == before['lanes']['b']['successors']
        assert len(after['children']) == 2 and before['children'][0] in after['children'] and not after['builds']
        assert not lab.read_rows('ledger_b', 'SELECT 1 FROM hydra_resource_reserved.predecessor_retirements')
        pred[6] = False
        for initial in (True, False):
            reply = issue('retire-grouped-predecessor', *death[3])
            assert reply == dict(target, status='retired', operation='3', mode='external-termination', released=initial)
            assert read_evidence(lab.read_rows) == after
        print('H8: settled successor, completed 1002 with predecessor still charged, then retired it once', flush=True)

    return finish


def reverse_succession(fleet: Fleet, services: Services, legacy, request):
    install = fleet.install
    lab = fleet.lab
    def ledger(sql):
        return lab.read_rows('ledger_b', 'SET search_path=hydra_resource_reserved; ' + sql).strip()

    roster = [fleet.reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-b.json'])]
    if lab.options.reverse == 'auto-settle':
        change_polling(fleet, autoSettle=True)
    (lab.work / 'b.nix.release').unlink()
    loss = DemoRun(request, 'b', 'attached-loss', force=True)
    assert loss.run_id == 1001

    def started():
        run(roster)
        return ledger('SELECT frontier,total FROM report_cursor WHERE request_id=1001') == '1|'

    wait_for(started, 'did not ingest the attached prefix')
    snapshot = read_evidence(lab.read_rows)
    assert ledger('SELECT operation FROM slot_grants WHERE held') == '3'
    assert snapshot['children'] == []
    death = terminate_evaluator(fleet, services.eval_b, 'b', loss.run_id)
    (lab.work / 'b.nix.release').touch()
    (lab.work / 'b.nix.done').touch()

    if legacy:
        for _ in range(3):
            result = subprocess.run(roster, text=True, capture_output=True, timeout=12)
            assert result.returncode and 'successor reservation refused' in result.stderr, (
                result.returncode, result.stdout, result.stderr[-400:])
        assert ledger('SELECT operation FROM slot_grants WHERE held') == '3'
        assert snapshot == read_evidence(lab.read_rows)
        print('One-unit attached ledger refused overlap three times; original grant and prefix unchanged.')
        return

    def transferred():
        run(roster)
        return ledger('SELECT count(*) FROM successor_delivery') == '1'

    wait_for(transferred, 'attached successor not delivered')
    loss.replay()
    expected = {1001: ('b', loss.trigger_id)}
    retained = read_evidence(lab.read_rows)
    if lab.options.reverse == 'auto-settle':
        # This observation is neither a fully released ledger nor a pending
        # transfer. Require the split *before* any manual settlement call.
        pred, winner = retained['lanes']['b']['ledger']
        assert pred[:7] == [1001, 0, 'succeeded', 4, 3, 0, True]
        assert winner[:7] == [1001, 0, 'succeeded', 4, 4, 1, False]
        assert retained['lanes']['b']['attempts'] == snapshot['lanes']['b']['attempts']
        [child] = retained['children']
        assert child[1] == 1001 and not retained['builds']
    else:
        delivered, charges = exact_evaluations(retained, expected, 1001, prefixes='ab', prefix='prefix')
        assert delivered[1001].endswith('-fleet-placeholder-b.drv')
        assert charges == [(1001, 0, 3), (1001, 1, 4)]
    if lab.options.reverse == 'repeat':
        retained = None
        retire_evaluation(fleet, 'b', 1001, loss.trigger_id, death)
        loss.replay()
    returning = lab.spawn([lab.paths['evaluator'], '--serve-postgres', str(install.eval_cfg_paths[1]),
                                  f'127.0.0.1:{install.eval_ports[1]}'], env=lab.evaluator_env)
    (lab.work / 'b.nix').write_text('attached-next')
    def listening():
        assert returning.poll() is None
        try:
            with socket.create_connection(('127.0.0.1', install.eval_ports[1]), timeout=1):
                return True
        except ConnectionRefusedError:
            return False

    wait_for(listening, 'B did not restart')
    strict = lab.options.reverse in ('strict', 'repair-only')
    interleaved = lab.options.reverse in ('interleaved', 'auto-repair', 'auto-settle')
    finish = None
    if strict or interleaved:
        for _ in range(2):
            run(roster)
            assert read_evidence(lab.read_rows) == retained
        if lab.options.reverse == 'repair-only':
            change_polling(fleet, autoSelect=False)
        if interleaved:
            finish = split_release(fleet, retained, death, roster)
            retained = None

    fresh = DemoRun(request, 'b', 'attached-next', force=True)
    assert fresh.run_id == 1002

    previous = held_position(lab) if strict or interleaved else None
    def trace(result):
        nonlocal previous
        current = held_position(lab)
        if current != previous or result.returncode:
            print('H8 held cursor (revision, request, generation, operation, bound):', previous, '->', current,
                  'exit', result.returncode, result.stdout.strip(), flush=True)
        previous = current

    prestart = require_fresh_evaluation(fleet, fresh, held_transfer=retained, on_visit=trace if previous else None)
    for _ in range(3):
        run(roster)
    fresh.replay()
    expected[1002] = ('b', fresh.trigger_id)
    if finish:
        finish()
    final, still_held = exact_evaluations(read_evidence(lab.read_rows), expected, 1001, prefixes='ab', prefix='prefix')
    assert still_held == ([(1001, 0, 3), (1001, 1, 4)] if retained is not None else [])
    assert final[1001].endswith('-fleet-placeholder-b.drv') and final[1002].endswith('-fleet-attached-next.drv')
    if lab.options.reverse != 'auto-settle':
        assert final[1001] == delivered[1001]
    print('Exact successor delivery on A, B returned, fresh request settled. Pre-Start refusal:', prestart, flush=True)
    if strict or interleaved:
        assert not prestart, 'H8: fresh request only completed after an earlier failed roster visit'
    return returning
