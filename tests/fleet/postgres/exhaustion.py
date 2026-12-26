import subprocess

from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluation import require_fresh_evaluation
from .evaluator_retirement import retire_evaluation, terminate_evaluator
from .fleet import Fleet
from .runtime import run, wait_for


# Optional H8 probe. Start where reverse_succession left off: one delivered
# takeover, then an ordinary successful evaluation on the original authority.
# No worker, synthetic death receipt, release, or mutation of application SQL.
def added_evidence(previous, current):
    # Preserve the complete previous projection, including the original
    # report bytes, winning assignment and accounting, across each phase.
    import copy
    delta = copy.deepcopy(current)
    for lane, tables in previous['lanes'].items():
        for name, rows in tables.items():
            for row in rows:
                delta['lanes'][lane][name].remove(row)
    for name in ('children', 'builds'):
        for row in previous[name]:
            delta[name].remove(row)
    return delta


def repeat_takeover(fleet: Fleet, returning, request, headroom):
    install = fleet.install
    lab = fleet.lab
    def ledger(sql):
        return lab.read_rows('ledger_b', 'SET search_path=hydra_resource_reserved; ' + sql).strip()

    def holds():
        return ledger('SELECT request_id, assignment FROM slot_grants LEFT JOIN recoverable_grants '
                      'USING(request_id,generation,operation) WHERE held ORDER BY 1,2').splitlines()

    def check_added(before, trigger, rescued=None):
        after = read_evidence(lab.read_rows)
        invocation = trigger.run_id
        selected, charges = exact_evaluations(added_evidence(before, after),
                                              {invocation: (trigger.lane, trigger.trigger_id)},
                                              rescued, prefixes='ab', prefix='prefix')
        assert selected[invocation].endswith(f'-fleet-{trigger.trigger_id}.drv')
        trigger.replay()
        assert after == read_evidence(lab.read_rows)
        return charges

    roster = [fleet.reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-b.json'])]
    before = read_evidence(lab.read_rows)
    first_pair = ['1001|0', '1001|1']
    assert holds() in ([], first_pair)
    previous_holds = holds()
    (lab.work / 'b.nix.release').unlink()
    (lab.work / 'b.nix').write_text('second-loss')
    second = DemoRun(request, 'b', 'second-loss', force=True)
    assert second.run_id == 1003

    def prefix():
        run(roster)
        return ledger('SELECT frontier,total FROM report_cursor WHERE request_id=1003') == '1|'

    wait_for(prefix, 'second prefix not retained')
    assert holds() == previous_holds + ['1003|0']
    assert returning.poll() is None
    death = terminate_evaluator(fleet, returning, 'b', second.run_id)
    (lab.work / 'b.nix.release').touch()

    prior = read_evidence(lab.read_rows)
    skipped = set()

    def transferred():
        attempt = subprocess.run(roster, text=True, capture_output=True, timeout=12)
        if attempt.returncode:
            # Older entries may observe the newly unavailable process
            # before 1003 itself gets its successor visit. Never tolerate
            # this on 1003, twice on an older entry, or after a mutation.
            entry = attempt.stdout.strip()
            assert (attempt.returncode == 1 and entry not in skipped
                    and entry in {'invocation 1001 advanced', 'invocation 1002 advanced'}
                    and attempt.stderr.strip().splitlines() == [
                        'hydra-scheduler: held evaluation 1003:0:3: no such thing (error code: 111, connection refused)',
                        'uncaught exception: visit failed (advanced): the evaluation pass had unavailable observations'
                    ]), (attempt.returncode, entry, attempt.stderr[-450:])
            print('Earlier roster entry observed the failed evaluator:', entry, flush=True)
            skipped.add(entry)
            assert read_evidence(lab.read_rows) == prior, 'other visit changed the failed grant or reports'
            return False
        return ledger('SELECT count(*) FROM successor_delivery') == '2'

    wait_for(transferred, 'second successor not delivered')
    second_holds = check_added(before, second, 1003)
    if not headroom:
        retire_evaluation(fleet, 'b', 1003, second.trigger_id, death)
        second_holds = check_added(before, second, 1003)
        assert not second_holds
    again = lab.spawn([lab.paths['evaluator'], '--serve-postgres', str(install.eval_cfg_paths[1]),
                              f'127.0.0.1:{install.eval_ports[1]}'], env=lab.evaluator_env)
    for _ in range(3):
        run(roster)
    expected_holds = previous_holds + (['1003|0', '1003|1'] if second_holds else [])
    assert holds() == expected_holds
    # A served both successors but was not charged on its own ledger.
    before = read_evidence(lab.read_rows)
    (lab.work / 'a.nix.done').touch()
    (lab.work / 'a.nix').write_text('a-control')
    independent = DemoRun(request, 'a', 'a-control', force=True)
    assert independent.run_id == 1
    require_fresh_evaluation(fleet, independent)
    assert not check_added(before, independent)
    print('H8: two B -> A deliveries and one fresh job on each lane; remaining holds:', holds(), flush=True)

    before = read_evidence(lab.read_rows)
    (lab.work / 'b.nix').write_text('after-two')
    queued = DemoRun(request, 'b', 'after-two', force=True)
    assert queued.run_id == 1004
    seen = []
    for index in range(8):  # two full cycles, not just visits to the three older entries
        attempt = subprocess.run(roster, text=True, capture_output=True, timeout=12)
        print('H8 full-lane visit:', attempt.returncode, attempt.stdout.strip(), attempt.stderr[-300:].strip(), flush=True)
        assert again.poll() is None and not attempt.returncode, attempt.stderr[-400:]
        seen.append(attempt.stdout.splitlines()[0])
        if (index + 1) % 4 == 0:
            assert sorted(seen) == [f'invocation {n} advanced' for n in range(1001, 1005)], seen
            seen.clear()
            print('After cycle', (index + 1) // 4, 'holds:', holds(), flush=True)
    queued.replay()
    if headroom or not expected_holds:
        require_fresh_evaluation(fleet, queued)
        assert not check_added(before, queued)
        assert holds() == expected_holds
        print('1004 succeeded and released independently. Prior holds:', holds())
        return
    delta = added_evidence(before, read_evidence(lab.read_rows))
    b = delta['lanes']['b']
    assert [row[:2] for row in b['runs']] == [[1004, 'after-two']]
    assert not (b['ledger'] or b['attempts'] or b['successors'] or delta['children'] or delta['builds']), delta
    assert not any(delta['lanes']['a'].values())
    assert holds() == first_pair + ['1003|0', '1003|1']
    assert not expected_holds, 'H8: evaluation 1004 replayed but no assignment or journal attempt after two full cycles'
