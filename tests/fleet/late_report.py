# The baseline must already have passed exact_evaluations. Compare the
# *whole* observation after the old producer returns, without weakening
# normal settlement to accept a second completed evaluation.
def exact_late_seal(before, after, lane, run_id, *, accepted, conflict):
    from copy import deepcopy
    import json
    expected = deepcopy(before)
    attempts = expected['lanes'][lane]['attempts']
    [index] = [i for i, row in enumerate(attempts) if row[:2] == [run_id, 0]]
    original = attempts[index]
    assert original[2:5] == [False, 1, None] and len(original[5]) == 1
    late = after['lanes'][lane]['attempts'][index]
    assert late[:5] == [run_id, 0, False, 2, b'"completed"'.hex()]
    assert late[6:] == original[6:], 'return changed producer input or authority'
    assert late[5][:1] == original[5] and len(late[5]) == 2 and late[5][1][0] == 1
    suffix = json.loads(bytes.fromhex(late[5][1][1]))
    assert suffix['attrPath'] == ['ci', 'job'] and 'out' in suffix['outputs']
    assert suffix['drvPath'] == conflict != accepted
    # The new seal and divergent bytes belong *only* to that journal.
    attempts[index] = late
    assert expected == after, 'return changed the ledger, ticket, child, other journal or execution'
