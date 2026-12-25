# Embedded only in the fresh post-pin PostgreSQL trial. Keep the existing
# four-plus-four saturation test intact as the unpooled comparison.
def group_budget(request, *, hosts):
    from concurrent.futures import ThreadPoolExecutor
    from copy import deepcopy
    from threading import Barrier

    policy = dict(pool='evaluators', resourceLimits=[dict(name='cpu', maximum=8)], maxPerLane=None)
    histories = {}
    for lane, receipt in zip('ab', (receipt_a, receipt_b)):
        q = receipt['managedWarmQueue']
        assert receipt.get('reserveWhileCold', False) is (not hosts) and receipt['scalerElection']
        assert q['evaluationGroupBudget'] == policy and q['evaluator']['resourceLimits'] == policy['resourceLimits']
        assert q['rule']['authority'] == authorities[0]
        histories[lane] = q['evaluator']['ledgerHistory']
        for change in (None, dict(policy, pool='other'), dict(policy, maxPerLane=4)):
            wrong = deepcopy(record)
            pins = wrong['receipt_' + lane]['managedWarmQueue']
            if change is None:
                del pins['evaluationGroupBudget']
            else:
                pins['evaluationGroupBudget'] = change
            refuse('Desired configuration', saved=wrong)
        (work / f'{lane}.nix.release').unlink()
        (work / f'{lane}.nix.done').touch()
        (work / f'{lane}.nix').write_text('budget-' + lane)
    assert len(set(histories.values())) == 2

    def visit(lane):
        return run([reconciler_bin, '--visit-roster', str(cfg_files[f'reconcile-{lane}.json'])]).strip()

    def local(lane):
        return {int(r) for r in read_rows('ledger_' + lane,
            'SELECT request_id FROM hydra_resource_reserved.slot_grants WHERE held').splitlines()}

    def prefixes():
        return {int(r) for r in read_rows('journal_a',
            'SELECT invocation FROM hydra_evaluation_journal.attempts '
            'WHERE number=0 AND next_ordinal=1 AND outcome IS NULL').splitlines()}

    def inspect(lane):
        return json.loads(run([reconciler_bin, '--inspect-group-evaluation-budget',
                               str(cfg_files[f'reconcile-{lane}.json'])]))

    def check(expected, queued):
        for lane in 'ab':
            assert local(lane) == expected[lane], (lane, local(lane), expected)
            snapshot = inspect(lane)
            assert all(snapshot.get(k) == v for k, v in policy.items()), snapshot
            obs = {row['jobset']: row for row in snapshot['enrolledLanes']}
            assert len(snapshot['enrolledLanes']) == 2 and set(obs) == set('ab')
            # The CLI has a registry reader only for its own lane.
            assert obs[lane]['queuedRegistrations'] == queued[lane], (lane, obs, queued)
            for name, ids in expected.items():
                assert obs[name]['heldCount'] == len(ids) and obs[name]['ledgerHistory'] == histories[name]
            used = sum(map(len, expected.values()))
            assert snapshot['usedUnits'] == [dict(name='cpu', units=used)]
            assert snapshot['availableUnits'] == [dict(name='cpu', units=8-used)]
            grants = snapshot['heldGrants']
            assert used == len(grants) <= 8
            assert {(g['id']['ledgerHistory'], int(g['id']['request'])) for g in grants} == {
                (histories[name], rid) for name, ids in expected.items() for rid in ids}
            assert all(g['held'] and int(g['id']['generation']) == 0 and int(g['id']['operation']) == 3
                       and g['demand'] == [dict(name='cpu', units=1)] for g in grants)

    def submit(lane, start, end):
        jobs = [DemoRun(request, lane, f'budget-{lane}-{i}', force=True) for i in range(start, end)]
        assert [j.run_id for j in jobs] == [i + (1000 if lane == 'b' else 0) for i in range(start, end)]
        return jobs

    def fill(lane, ids):
        def ready():
            visit(lane)
            return local(lane) == ids and ids <= prefixes()
        wait_for(ready, f'{lane}: did not start {ids}', seconds=45)

    empty = dict(a=set(), b=set())
    clear = dict(a=0, b=0)
    check(empty, clear)
    # The receiver must see exactly the queue the gateway and reconciler
    # used. No cache access: no trigger exists at either read boundary.
    folder = work / 'budget-receiver'
    folder.mkdir()
    profile = work / 'recovery-budget.json'
    receiver = nix_cfg('recoveryConfig', dict(receipt=receipt_a, cacheBucket='hydra-fleet-cache',
        region='us-east-2', trustedPublicKey='hydra-test-1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
        directory=str(folder.resolve())))
    assert receiver['managedWarmQueue'] == receipt_a['managedWarmQueue']
    profile.write_text(json.dumps(receiver))
    prior = read_evidence(read_rows)
    result = subprocess.run([issuer_bin, '--recover-published-from-cache', str(profile), 'not-submitted'],
                            text=True, capture_output=True, timeout=15)
    assert result.returncode == 1 and not result.stdout and not list(folder.iterdir()), result
    assert read_evidence(read_rows) == prior
    if 'unsupported grouped issuer field: evaluationGroupBudget' in result.stderr:
        print('H15: BLOCKER: cold receiver rejects evaluationGroupBudget before lookup', flush=True)
    else:
        assert 'missing grouped realization' in result.stderr, result.stderr
        print('H15: receiver accepted queue, refused missing realization', flush=True)
    jobs = submit('a', 1, 6)
    five = set(range(1, 6))
    fill('a', five)
    check(dict(a=five, b=set()), clear)
    print('H15: A borrowed a fifth unit with B idle; three units available', flush=True)
    jobs += submit('b', 1, 3)
    fill('b', {1001, 1002})
    check(dict(a=five, b={1001, 1002}), clear)
    jobs += submit('a', 6, 7) + submit('b', 3, 4)

    def round_trip():
        # Restart the real CLI each time. Both independent ledgers contend
        # for the last unit; neither can decide from its local count alone.
        start = Barrier(2, timeout=10)
        def drive(lane):
            start.wait()
            return visit(lane)
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(drive, 'ab'))

    seen = {'a': [], 'b': []}
    for _ in range(12):
        for lane, reply in zip('ab', round_trip()):
            seen[lane].append(reply.splitlines()[0])
        assert len(local('a') | local('b')) <= 8
    assert seen['a'].count('invocation 6 advanced') == 2 and seen['b'].count('invocation 1003 advanced') == 4, seen
    full = {lane: local(lane) for lane in 'ab'}
    active = full['a'] | full['b']
    assert len(active) == 8 and five | {1001, 1002} <= active and len(active & {6, 1003}) == 1, full
    wait_for(lambda: prefixes() == active, 'held producer missing')
    winner, waiting = ('a', 'b') if 6 in active else ('b', 'a')
    check(full, clear | {waiting: 1})
    before = read_evidence(read_rows)
    for job in jobs:
        job.replay()
    assert read_evidence(read_rows) == before and not before['children']
    print('H15: eighth unit to', winner, 'ninth queued on', waiting, 'across repeated process replacements', flush=True)
    (work / f'{winner}.nix.release').touch()
    all_ids = {lane: {j.run_id for j in jobs if j.lane == lane} for lane in 'ab'}
    def admitted():
        round_trip()
        return not local(winner) and local(waiting) == prefixes() == all_ids[waiting]
    wait_for(admitted, 'freed capacity not borrowed', seconds=45)
    check(empty | {waiting: all_ids[waiting]}, clear)
    (work / f'{waiting}.nix.release').touch()
    def settled():
        round_trip()
        return not (local('a') or local('b')) and read_rows('managed',
            'SELECT count(*) FROM hydra_realization_registration.bindings').strip() == '9'
    wait_for(settled, 'incomplete delivery after release', seconds=45)
    check(empty, clear)
    final = read_evidence(read_rows)
    chosen, charges = exact_evaluations(final, {j.run_id: (j.lane, j.trigger_id) for j in jobs},
                                        None, shared=True, prefixes='ab', prefix='prefix')
    assert not charges and not final['builds']
    assert chosen == {j.run_id: '/nix/store/' + '1' * 32 + f'-fleet-budget-{j.lane}.drv' for j in jobs}
    for job in jobs:
        job.replay()
    round_trip()
    check(empty, clear)
    assert read_evidence(read_rows) == final
    print('H15: ninth admitted after release; nine exact children and replays; no local or common charges', flush=True)
