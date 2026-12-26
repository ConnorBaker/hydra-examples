from settlement import read_evidence


# First verify the transfer and either the delivered child or (only in the
# explicit no-job control) the absent selection. Release proves neither.
# The caller owns the positive termination proof, if any.
# The public paired commands, NOT the test, perform all release writes.
def verify_evaluator_release(read_rows, issue, lane, rid, trigger, evidence, *, no_job=False):
    import json
    from copy import deepcopy
    db = 'ledger_' + lane
    def retired():
        # The previous published installation has the selection trigger
        # but no retirement table until the first retirement operation.
        if read_rows(db, "SELECT to_regclass('hydra_resource_reserved.predecessor_retirements') IS NULL").strip() == 't':
            return []
        return [json.loads(s) for s in read_rows(db, '''
          SELECT json_build_array(request_id,generation,predecessor,successor,mode,convert_from(evidence,'UTF8'))
          FROM hydra_resource_reserved.predecessor_retirements ORDER BY request_id,generation
        ''').splitlines()]

    def compare():
        actual = read_evidence(read_rows)
        assert actual == expected, ('an unapproved field changed', [row[:11] for row in actual['lanes'][lane]['ledger']])
        assert retired() == saved

    def call(action, *args, refuse=None):
        rc, out, err = issue(action, *args)
        if refuse:
            assert rc == 1 and not out and refuse in err, (rc, out, err[-400:])
            compare()
            return
        assert not rc, (rc, out, err[-500:])
        return json.loads(out)

    expected = deepcopy(read_evidence(read_rows))
    data = expected['lanes'][lane]
    assert [r[1] for r in data['runs'] if r[0] == rid] == [trigger]
    first, next_row = [row for row in data['ledger'] if row[0] == rid and row[5] is not None]
    pred, succ = first[4], next_row[4]
    assert (first[5], next_row[5]) == (0, 1) and pred != succ
    assert all(r[1:4] == [0, 'pending', succ] and r[6] is True for r in (first, next_row))
    [edge] = [r for r in data['successors'] if r[0] == rid]
    assert edge[:4] == [rid, 0, pred, succ] and edge[4]
    delivered = [r for r in expected['children'] if r[1] == rid]
    if no_job:
        assert not delivered and edge[5:14] == [None] * 9
        outcome = 'no selection or delivery'
    else:
        [child] = delivered
        assert edge[5:7] == [child[0], 'successor-selection-v1'] and edge[13] == child[6]
        outcome = 'exact delivery'
    saved = retired()
    assert not any(r[0] == rid for r in saved)
    settle, retire = 'settle-grouped-successor', 'retire-grouped-predecessor'
    journal = ['--predecessor-quiescent']
    target = {'request': str(rid), 'generation': '0'}
    if evidence:
        assert evidence[:3] == (lane, rid, pred)
        call(retire, *evidence[3][:-1], 'timeout', refuse='invalid termination proof')
    for initial in (True, False):
        answer = call(settle)
        assert answer.pop('decision') and answer == dict(target, status='settled', operation=str(succ), released=initial), answer
        first[2] = next_row[2] = 'succeeded'
        next_row[6] = False
        compare()
    print(f'H8 {lane}/{rid}: settled {succ} exactly once, only {pred} held; immutable transfer and reports; {outcome}', flush=True)
    if evidence:
        call(retire, *journal, refuse='predecessor journal')
        mode, args = 'external-termination', evidence[3]
    else:
        mode, args = 'journal-quiescent', journal
    for initial in (True, False):
        answer = call(retire, *args)
        assert answer == dict(target, mode=mode, status='retired', operation=str(pred), released=initial), answer
        if initial:
            first[6] = False
            [new] = [r for r in retired() if r[0] == rid]
            assert new[:5] == [rid, 0, pred, succ, mode]
            if evidence:
                tag, provider, instance, actor, proof = new[5].split(':')
                assert tag == 'host-terminated' and actor.startswith('eval-') and [provider, instance, proof] == args[1:]
            else:
                assert json.loads(new[5]) == [2, b'"completed"'.hex()], new[5]
            saved.append(new)
        compare()
    if evidence:
        call(retire, *journal, refuse='conflicting predecessor retirement evidence')
        call(retire, *args[:-1], args[-1] + '-different', refuse='conflicting predecessor retirement evidence')
    assert call(settle)['released'] is False
    compare()
    print(f'H8 {lane}/{rid}: retired {pred} by {mode} exactly once, no holds, immutable evidence; {outcome}', flush=True)
    return expected
