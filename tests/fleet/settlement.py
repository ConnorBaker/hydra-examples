"""Independent read-only evidence for the grouped PostgreSQL demos.

These are postconditions on a quiescent test fixture, *not* a transaction
across databases. Never construct a live installer receipt from these rows.
The test driver supplies the psql transport; see tests/fleet/rescue.py.
"""
from hashlib import sha256 as _sha256
import json as _json
from typing import NamedTuple as _NamedTuple


class ObservedGrant(_NamedTuple):
    # A worker can be reused. Match the request held during the observation,
    # not merely an operation, claimant and actor shared with a later job.
    request: int
    operation: int
    claimant: int
    actor: str | None
    retirement: str | None = None


def unique_processes(observed):
    # Check the entire sample, including already-observed jobs. Do not hide
    # duplicates by filtering to jobs that haven't entered the log yet.
    jobs = [job[1] for job in observed.values() if job]
    assert len(set(jobs)) == len(jobs), observed
    return observed


_REGISTRATIONS = """
SELECT json_build_array(invocation,convert_from(trigger_id,'UTF8'),
  encode(sha256(scope),'hex'),encode(sha256(submission),'hex'),encode(sha256(binding),'hex'))
FROM hydra_jobset_run_registry.runs ORDER BY invocation
"""
_ATTEMPTS = """
SELECT json_build_array(invocation,number,prelaunch,next_ordinal,encode(outcome,'hex'),
  ARRAY(SELECT json_build_array(ordinal,encode(report,'hex'))
        FROM hydra_evaluation_journal.reports r
        WHERE (r.invocation,r.number)=(a.invocation,a.number) ORDER BY ordinal),
  encode(source,'hex'),(SELECT convert_from(identity,'UTF8') FROM hydra_evaluation_journal.authority))
FROM hydra_evaluation_journal.attempts a ORDER BY invocation,number
"""
_LEDGER = """
SELECT json_build_array(request_id,generation,state,winning_operation,operation,assignment,
  held,frontier,total,encode(outcome,'hex'),pending IS NOT NULL,
  CASE WHEN g.assignment IS NOT NULL THEN json_build_object(
    'claimant',g.claimant::text,'descriptor',convert_from(g.descriptor,'UTF8'),
    'policy',(SELECT encode(policy,'hex') FROM hydra_resource_reserved.report_policy),
    'enrollment',(SELECT convert_from(evidence,'UTF8')::json #> '{original,evaluation}'
      FROM hydra_resource_reserved.proposal_enrollment
      WHERE (request_id,generation,operation)=(g.request_id,g.generation,g.operation))) END,
  ARRAY(SELECT json_build_array(ordinal,convert_from(name,'UTF8')::json,encode(report,'hex'))
        FROM hydra_resource_reserved.report_rows rr
        WHERE (rr.request_id,rr.generation,rr.operation)=(g.request_id,g.generation,g.operation)
        ORDER BY ordinal))
FROM hydra_resource_reserved.recoverable_requests r
LEFT JOIN hydra_resource_reserved.recoverable_grants g USING(request_id,generation)
LEFT JOIN hydra_resource_reserved.slot_grants s USING(request_id,generation,operation)
LEFT JOIN hydra_resource_reserved.report_cursor c USING(request_id,generation,operation)
ORDER BY request_id,generation,assignment
"""
_SUCCESSORS = """
SELECT json_build_array(request_id,generation,predecessor,successor,encode(sha256(evidence),'hex'),
  child,t->'version',t->'parent',t->'original'->0,t->'successor'->0,
  t->'retained',t->'compared',t->'suffix',encode(sha256(decode(t->>'citation','hex')),'hex'),
  json_build_object('trigger',t->'trigger','policy',t->'policy',
    'descriptors',json_build_array(t->'original'->1,t->'successor'->1),
    'transfer',convert_from(e.evidence,'UTF8')::json,
    'installed',(SELECT encode(policy,'hex') FROM hydra_resource_reserved.report_policy),
    'authorized',ARRAY(SELECT convert_from(g.descriptor,'UTF8')
      FROM hydra_resource_reserved.recoverable_grants g
      WHERE (g.request_id,g.generation)=(e.request_id,e.generation)
        AND g.operation IN (e.predecessor,e.successor) ORDER BY g.assignment)))
FROM hydra_resource_reserved.report_successors e
LEFT JOIN (SELECT request_id,generation,convert_from(ticket,'UTF8')::json AS t
           FROM hydra_resource_reserved.successor_selection) tickets USING(request_id,generation)
LEFT JOIN hydra_resource_reserved.successor_delivery USING(request_id,generation)
ORDER BY request_id,generation
"""
_CHILDREN = """
SELECT json_build_array(request_id,invocation,attempt,ordinal::numeric,
  convert_from(name,'UTF8')::json,convert_from(selection,'UTF8'),encode(sha256(evidence),'hex'),
  convert_from(evidence,'UTF8'))
FROM hydra_realization_registration.bindings ORDER BY request_id
"""
_BUILDS = """
SELECT json_build_array(request_id,generation,r.state,winning_operation,operation,assignment,
  held,claimant,l.state,encode(l.instance,'hex'),encode(l.quiet_evidence,'hex'),
  encode(sha256(success_reference),'hex'),convert_from(descriptor,'UTF8')::json->>'work')
FROM hydra_resource_reserved.recoverable_requests r
LEFT JOIN hydra_resource_reserved.recoverable_grants g USING(request_id,generation)
LEFT JOIN hydra_resource_reserved.slot_grants s USING(request_id,generation,operation)
LEFT JOIN hydra_resource_reserved.launches l USING(request_id,generation,assignment)
ORDER BY request_id,generation,assignment
"""


def read_evidence(query):
    def rows(database, sql):
        return [_json.loads(line) for line in query(database, sql).splitlines()]

    lanes = {}
    for lane in ('a', 'b'):
        lanes[lane] = {
            'runs': rows('source_' + lane, _REGISTRATIONS),
            'attempts': rows('journal_' + lane, _ATTEMPTS),
            'ledger': rows('ledger_' + lane, _LEDGER),
            'successors': rows('ledger_' + lane, _SUCCESSORS),
        }
    return {'lanes': lanes, 'children': rows('managed', _CHILDREN), 'builds': rows('managed', _BUILDS)}


def unique_by(rows, key):
    result = {key(row): row for row in rows}
    assert len(result) == len(rows), 'duplicate durable identity'
    return result


def exact_authorization(binding, run, rows):
    # Lean encodes a tuple as right-associated pairs. A matching child and
    # ordinal do not bind a ticket to the source submission or either grant.
    # Compare the launch to the independent source DB. Compare *both* the
    # transfer receipt and ticket to the ledger's policy and assignments.
    launch = binding['trigger']
    scope, (token, (submission, resolution)) = launch
    assert run[1] and run[1].encode().hex() == token, 'wrong successor trigger'
    fields = (scope.encode(), bytes.fromhex(submission), bytes.fromhex(resolution))
    assert run[2:] == [_sha256(raw).hexdigest() for raw in fields], 'different registered run'
    policy, descriptors = binding['installed'], binding['authorized']
    assert policy and binding['policy'] == policy, 'different selection policy'
    assert len(descriptors) == 2 and descriptors == binding['descriptors'], 'different evaluator grants'
    assert descriptors[0] != descriptors[1] and all(descriptors)
    assert binding['transfer'] == ['report-successor-v1', [policy, [launch, [descriptors, rows]]]], \
        'transfer receipt does not bind this selection'


def exact_transfer(edge, original, replacement, child, before, after, run):
    # A successor isn't a second report_rows stream: its committed pages
    # live in an immutable selection ticket. Inspect the *whole* ticket's
    # observed range and the child registered under the original attempt.
    rid, generation = original[:2]
    assert edge[:4] == [rid, generation, original[4], replacement[4]] and edge[4]
    assert edge[5:7] == [child[0], 'successor-selection-v1'] and edge[13] == child[6]
    assert list(map(int, edge[7])) == [rid, generation]
    assert int(edge[8]) == original[4] != replacement[4] == int(edge[9])
    retained, compared, suffix = edge[10:13]
    exact_authorization(edge[14], run, retained['rows'])
    # A terminal marker may arrive between reads but can never disappear.
    assert compared['marker'] is None or compared['marker'] == suffix['marker'], 'terminal marker regressed'
    assert before[0] is None and len(before[1]) == 1
    assert after[1][:1] == before[1] and len(after[1]) == 2
    for page, start, expected in ((retained, 0, before[1]), (compared, 0, before[1]), (suffix, 1, after[1][1:])):
        assert page['start'] == start and [[n, raw.encode().hex()] for n, raw in page['rows']] == expected, (rid, start)
        if page['marker'] is not None:
            # The new authority can seal even before its prefix read. The
            # original frozen page was necessarily unsealed.
            assert page is not retained and page['marker'] == [len(after[1]), after[0]], (rid, start, page['marker'])


def exact_producer(row, registered, source, authority):
    # A matching ordinal and derivation do not bind the producer to the
    # submitted request. Follow the protected grant to the actual journal.
    rid, attempt, authorization = row[0], row[5], row[-2]
    assert authorization['claimant'] and authorization['policy']
    if attempt == 0:
        enrolled = authorization['enrollment']
        assert enrolled['invocation'] == str(rid) and enrolled['number'] == '0'
        assert registered[2:] == [_sha256(bytes.fromhex(enrolled[key])).hexdigest()
                                  for key in ('scope', 'request', 'binding')], 'different original enrollment'
    descriptor = _json.loads(_json.loads(authorization['descriptor'])['work'])
    assert descriptor['invocation'] == str(rid) and descriptor['attempt'] == str(attempt)
    assert descriptor.get('requiresAuthority') is True, 'expected authority-qualified journal work'
    assert authority and descriptor['authority'] == authority
    token = bytes(descriptor['operation'])
    assert len(token) == 32
    # Profiles.journalBinding on the pinned attributed operation path.
    assert bytes.fromhex(source) == b'\0hydra.jobset-operation.v1' + token + descriptor['profileBinding'].encode(), \
        'different producer input'


def exact_citation(child, first, winner, raw, source, authority):
    # The successor ticket commits to the child's citation digest. Ordinary
    # deliveries have no ticket. In both cases check the *contents* against
    # the selected bytes, immutable policy, charged producer and journal.
    assert _sha256(child[7].encode()).hexdigest() == child[6], 'different child evidence'
    citation = _json.loads(child[7])
    rid, generation, operation, assignment = winner[0], winner[1], winner[4], winner[5]
    producer = winner[-2]
    assert citation['managedEvaluation'] == [producer['policy'], [str(rid), str(generation)]]
    assert citation['firstEvaluation'] == [producer['claimant'], [producer['descriptor'], raw.decode()]], \
        'different selected evaluator or report bytes'
    if assignment:
        original = first[-2]
        assert original['policy'] == producer['policy']
        assert citation['predecessorEvaluation'] == [str(first[4]), [original['claimant'], original['descriptor']]]
    else:
        assert 'predecessorEvaluation' not in citation
    report = _json.loads(raw)
    reference = citation['headlessReport']
    expected = dict(invocation=str(rid), attempt=str(assignment), authority=authority, binding=source,
                    operation=str(operation), assignment=str(assignment), ordinal=str(child[3]),
                    name=child[4], output=child[5], derivation=report['drvPath'],
                    # Iets writes an object; the charged citation encodes
                    # the decoded job's Array (String × Option String).
                    outputs=[[name, path] for name, path in report['outputs'].items()])
    different = [k for k, v in expected.items() if reference.get(k) != v]
    assert not different, (rid, 'different cited report', different)


def exact_evaluations(snapshot, expected, rescued, *, prefixes=None, prefix='a_prefix', shared=False):
    """expected: {invocation: (lane, trigger)}. Report H8 separately from delivery."""
    assert type(shared) is bool
    if not isinstance(rescued, tuple):
        rescued = () if rescued is None else (rescued,)
    assert all(type(rid) is int and rid in expected for rid in rescued)
    takeovers = set(rescued)
    assert len(takeovers) == len(rescued)
    # Runs, grants and successor tickets belong to their source. Attempts
    # belong to the physical journals queried, regardless of which source.
    routes = {'a': ('a', 'b'), 'b': ('a', 'b') if shared else ('b', 'a')}
    assert snapshot['lanes'].keys() == routes.keys()
    journals = {}
    selected = {}
    children = unique_by(snapshot['children'], lambda r: r[1])
    assert children.keys() == expected.keys(), (list(children), list(expected))
    outstanding = []
    for slot, data in snapshot['lanes'].items():
        for invocation, number, prelaunch, count, seal, rows, source, authority in data['attempts']:
            assert type(number) is int and number in (0, 1), (slot, invocation, number)
            assert not prelaunch and count == len(rows) and count > 0, (invocation, number, count)
            key = (slot, invocation, number)
            assert key not in journals
            journals[key] = (seal, rows, source, authority)
    required = {(routes[lane][number], rid, number) for rid, (lane, _) in expected.items()
                for number in range(2 if rid in takeovers else 1)}
    assert journals.keys() == required, ('wrong physical journal attempts', journals.keys() ^ required)
    for lane, data in snapshot['lanes'].items():
        slots = routes[lane]
        wanted = {rid: trigger for rid, (owner, trigger) in expected.items() if owner == lane}
        observed = unique_by(data['runs'], lambda r: r[0])
        assert {k: r[1] for k, r in observed.items()} == wanted, (lane, observed, wanted)
        cursors = assignments(data['ledger'], managed=False)
        links = unique_by(data['successors'], lambda r: r[0])
        for rid in wanted:
            takeover = rid in takeovers
            previous = len(outstanding)
            winner = int(takeover)
            current = cursors[rid, winner]
            first = cursors[rid, 0]
            if takeover:
                exact_transfer(links.pop(rid), first, current, children[rid],
                               journals[slots[0], rid, 0], journals[slots[1], rid, 1],
                               observed[rid])
            for number in range(winner + 1):
                row = cursors.pop((rid, number))
                _, generation, state, winning, operation, _, held, frontier, total, marker, pending, _, reports = row
                assert generation == 0 and winning == current[4] and (operation == winning) == (number == winner)
                assert not pending and held is not None
                if state != 'succeeded' or held:
                    # Isolate one exact upstream gap, never generalize it to
                    # other requests or the separately charged build ledger.
                    assert takeover and state == 'pending' and held is True, row[:11]
                    outstanding.append((rid, number, operation))
                terminal, recorded, source, authority = journals.pop((slots[number], rid, number))
                exact_producer(row, observed[rid], source, authority)
                if number == 0 or frontier is not None:
                    assert frontier == len(reports)
                    assert [[i, raw] for i, _, raw in reports] == recorded, (rid, number, 'journal/ledger mismatch')
                    assert all(_json.loads(bytes.fromhex(raw))['attrPath'] == name for _, name, raw in reports)
                else:
                    # exact_transfer checked all bytes against the selection.
                    assert reports == [] and total is None and marker is None
                names = [prefix] if takeover or lane in (prefixes or ()) else []
                if number == winner:
                    names.append('job')
                    assert terminal and _json.loads(bytes.fromhex(terminal)) == 'completed', (rid, number, terminal)
                    # A seal arriving after the last page may settle the
                    # parent without annotating the pre-existing cursor.
                    assert (total, marker) in [(None, None), (len(recorded), terminal)], (rid, total, marker)
                else:
                    assert terminal is None and total is None and marker is None, rid
                assert len(names) == len(recorded), (rid, number, names, len(recorded))
                for i, (ordinal, raw) in enumerate(recorded):
                    report = _json.loads(bytes.fromhex(raw))
                    assert ordinal == i and report['attrPath'] == ['ci', names[i]], (rid, i)
                    if names[i] == 'job':
                        child = children[rid]
                        assert child[2:6] == [0, i, ['ci', 'job'], 'out'] and child[6], (rid, child[:6])
                        assert rid not in selected and 'out' in report['outputs']
                        exact_citation(child, first, current, bytes.fromhex(raw), source, authority)
                        selected[rid] = report['drvPath']
            # H8, if observed, must account for both holds on this exact
            # transfer. Two half-pairs on different ledgers are not a pair.
            assert [n for _, n, _ in outstanding[previous:]] in ([], [0, 1]), outstanding
        assert not cursors and not links, (lane, list(cursors), list(links))
    assert not journals and selected.keys() == expected.keys(), (list(journals), list(selected))
    if outstanding:
        print('H8: completed journal and delivered child but evaluator parent pending, holds:', outstanding, flush=True)
    return selected, outstanding


def assignments(rows, *, managed):
    # A refusal can persist as a distinct operation, but it never acquired
    # an assignment. It must neither launch nor account for any charge.
    unique_by(rows, lambda r: (r[0], r[1], r[4]))
    authorized = []
    for row in rows:
        if row[5] is not None:
            authorized.append(row)
            continue
        assert row[1] == 0 and row[4] is not None and row[3] != row[4] and row[6] is False, row[:7]
        if managed:
            assert row[7] is not None and row[8:11] == [None] * 3
        else:
            assert row[7:] == [None, None, None, False, None, []]
    return unique_by(authorized, lambda r: (r[0], r[5]))


def exact_builds(snapshot, selected, *, reassigned=None, physical=None, unused=None, joined=None):
    children = unique_by(snapshot['children'], lambda r: r[0])
    grants = assignments(snapshot['builds'], managed=True)
    assert physical is not None, 'missing execution observations'
    expected = dict(physical)
    assert len(children) == len(selected)
    # These are three distinct *observations*, not alternatives chosen
    # after inspecting the database. No run may occupy two categories.
    replaced = [rid for rid in (reassigned, unused, joined) if rid is not None]
    assert len(replaced) == len(set(replaced)) and set(replaced) <= selected.keys()
    for key, (_, rid, *_) in children.items():
        final = int(rid in replaced)
        winner = grants[key, final]
        for assignment in range(final + 1):
            row = grants.pop((key, assignment))
            _, generation, result, winning, operation, _, held, claimant, launch, actor, quiet, receipt, work = row
            assert generation == 0 and result == 'succeeded' and receipt and winning == winner[4], row[:9]
            assert (operation == winning) == (assignment == final)
            assert held is False
            # An unused assignment is an authorization, not a refused
            # proposal. It has no worker, occurrence or death evidence.
            # Permit it only for the independently identified first grant.
            no_show = rid == unused and assignment == 0
            if no_show:
                assert (launch, actor, quiet) == ('retired-unused', None, None), row[:11]
                assert ObservedGrant(key, operation, claimant, None) == expected.pop((rid, 0))
                assert winner[7] != claimant
            else:
                assert launch == 'retired-claimed' and actor, row[:9]
                witness = expected.pop((rid, assignment))
                assert witness.actor is not None
                assert (key, operation, claimant, actor) == (
                    witness.request, witness.operation, witness.claimant, witness.actor.encode().hex()), (rid, row[:10])
                # Both fixtures observe a real sandbox for every winner. A
                # prevention or a termination is not evidence of its join.
                if assignment == final:
                    assert witness.retirement is None
                    assert quiet == b'whole-action-joined'.hex(), (rid, 'winner did not join', quiet)
                else:
                    assert witness.retirement and quiet == witness.retirement.encode().hex(), 'different retirement evidence'
                    assert (witness.retirement == 'whole-action-joined') == (rid == joined), 'join is not termination'
                    assert winner[7] != claimant and winner[9] != actor, 'expected an independent replacement'
            assert work.startswith('hydra-realization:1:')
            assert _json.loads(work.removeprefix('hydra-realization:1:'))['derivationPath'] == selected[rid]
    assert not grants and not expected, (list(grants), list(expected))


def publication_retried(trace, client, path):
    # Checked only for exact advertisements, never for an unrelated object,
    # gateway, readiness probe or the independent backend receiver.
    lost = withheld = False
    for line in trace.splitlines():
        fields = line.split()
        if len(fields) != 5 or fields[2] != client or fields[4] != path:
            continue
        event, status, _, method, _ = fields
        if event == 'discarded' and method == 'PUT' and status == '200':
            assert not lost, 'unexpected second dropped commit'
            lost = True
        elif lost and event == 'withheld' and status == 'retry':
            withheld = True
        elif lost and withheld and event == 'forwarded' and method in ('HEAD', 'GET', 'PUT') and status == '200':
            return True
    return False
