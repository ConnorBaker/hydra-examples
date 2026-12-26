import json
import subprocess

from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .activation import wake_workers
from .evaluation import require_fresh_evaluation
from .fleet import Fleet
from .runtime import run, wait_for


# PostgreSQL-only control for H10. Two packaged visitors, a real TLS
# ledger and destination, and a fixture producer. No worker or Pod starts.
def check_visits(replies, mode, reason, request, unavailable):
    # A clean poller exit on TERM is not proof that the pass transferred.
    # Match the actual delivery key, not the cursor winner or the other lane.
    polling = mode != 'visit'
    verified = mode == 'poll' and not unavailable
    results = []
    for status, out, err in replies:
        head, *rest = out.splitlines()
        verb = head.removeprefix('invocation 1 ')
        assert head == f'invocation 1 {verb}' and verb in ('advanced', 'superseded')
        if not err:
            assert status == 0 and rest == ['transferred']
            outcome = 'transferred'
        else:
            assert status == (0 if polling else 1) and not rest, (status, out, err)
            prefix = ('hydra-evaluation-reconciler-postgres: roster visit: '
                      if polling else 'uncaught exception: ')
            detail = (f'optimistic checkpoint contention ({verb}; peer committed verified child {request}:0)'
                      if verified else f'visit failed ({verb})')
            assert err.splitlines() == [f'{prefix}{detail}: {reason}'], err
            outcome = 'verified' if verified else 'unclassified'
        results.append((verb, outcome))
    assert sorted(v for v, _ in results) == ['advanced', 'superseded']
    assert sum(outcome == 'transferred' for _, outcome in results) == 1, results
    return results


def checkpoint_race(fleet: Fleet, gateway, transfer, case):
    lab = fleet.lab
    mode, gate = case.split('-')
    assert mode in ('visit', 'poll', 'legacy')
    polling = mode != 'visit'
    unavailable = gate == 'unavailable'
    if unavailable:
        assert polling
        gate = 'report'
    registration = gate == 'registration'
    assert gate in ('registration', 'report')
    database = 'managed' if registration else 'ledger_a'
    table = 'hydra_realization_registration.bindings' if registration else 'hydra_resource_reserved.report_rows'
    roster = [fleet.reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-a.json'])]
    scheduler = [fleet.scheduler, 'schedule-managed-warm-shared-group', str(fleet.cfg_files['shared-schedule.json']), '--once']

    def sql(stmt):
        return lab.read_rows(database, stmt).strip()

    def start(command):
        proc = lab.spawn(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return proc

    # Both triggers are durable. Only B has selected a build. The worker
    # name need not match the lane: 19 can be held for B before A finishes.
    (lab.work / 'a.nix.release').unlink()
    a, b = (DemoRun(gateway, lane, f'burst-{lane}') for lane in 'ab')
    assert (a.run_id, b.run_id) == (1, 1001)

    def prefix():
        run(roster)
        return lab.read_rows('ledger_a', 'SELECT frontier,total FROM hydra_resource_reserved.report_cursor').strip() == '1|'

    wait_for(prefix, 'missing committed prefix')
    transfer('b', b.trigger_id)
    (lab.work / 'b.nix.done').touch()
    assert not require_fresh_evaluation(fleet, b)
    run(scheduler)
    before = read_evidence(lab.read_rows)
    child, = before['children']
    grant, = before['builds']
    assert child[1] == b.run_id and grant[:8] == [child[0], 0, 'pending', 81, 81, 0, True, 19]
    assert grant[8:12] == [None] * 4
    original, = before['lanes']['a']['ledger']
    assert original[:9] == [a.run_id, 0, 'pending', 3, 3, 0, True, 1, None] and len(original[12]) == 1
    run(scheduler)
    assert read_evidence(lab.read_rows) == before
    for suffix in ('release', 'done'):
        (lab.work / f'a.nix.{suffix}').touch()
    sealed = 'SELECT next_ordinal FROM hydra_evaluation_journal.attempts WHERE outcome IS NOT NULL'
    wait_for(lambda: lab.read_rows('journal_a', sealed).strip() == '2', 'journal not sealed')

    # Hold a write, not the initial verification. The second client waits
    # transitively on the first. Never edit a ticket, grant or cursor.
    def barrier(db, relation, lock, tag):
        proc = start([lab.psql, '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', db, '-c',
                      f"BEGIN; SET application_name='{tag}'; LOCK TABLE {relation} IN {lock} MODE; "
                      "SELECT pg_sleep(60); ROLLBACK"])
        pid = int(wait_for(lambda: sql(f"SELECT pid FROM pg_stat_activity WHERE application_name='{tag}' "
                                      "AND wait_event='PgSleep'"), f'missing {tag}', seconds=8))
        return pid, proc

    def release(pair):
        pid, proc = pair
        assert sql(f"SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE pid={pid} AND wait_event='PgSleep'") == 't'
        assert proc.wait(timeout=5) != 0

    def relation_waiters(blocker, db, count):
        raw = lab.read_rows(db, f"""SELECT json_build_array(a.pid, left(a.query,900), l.relation::regclass, l.mode)
            FROM pg_stat_activity a JOIN pg_stat_ssl s USING(pid) JOIN pg_locks l USING(pid)
            WHERE a.datname=current_database() AND s.ssl AND a.state='active' AND a.wait_event='relation'
            AND {blocker}=ANY(pg_blocking_pids(a.pid)) AND l.locktype='relation' AND NOT l.granted
            ORDER BY a.pid""")
        rows = [json.loads(line) for line in raw.splitlines()]
        return rows if len(rows) == count else None

    owner, holder = barrier(database, table, 'SHARE', 'checkpoint-barrier')
    waiters = f"""WITH RECURSIVE blocked(pid) AS (
        VALUES ({owner}) UNION SELECT a.pid FROM pg_stat_activity a JOIN blocked b ON b.pid=ANY(pg_blocking_pids(a.pid)))
        SELECT a.pid, a.wait_event, array_to_string(pg_blocking_pids(a.pid),','), left(a.query,42)
        FROM pg_stat_activity a JOIN pg_stat_ssl s USING(pid) JOIN blocked USING(pid)
        WHERE a.datname=current_database() AND a.pid<>{owner} AND s.ssl AND a.state='active' ORDER BY a.pid"""

    def contenders(n):
        rows = [row.split('|') for row in sql(waiters).splitlines()]
        return rows if len(rows) == n else None

    race = [fleet.reconciler, '--poll-roster', roster[-1]] if polling else roster
    revision = 'SELECT revision FROM hydra_resource_reserved.trigger_cursor'
    initial = int(lab.read_rows('ledger_a', revision))

    first = start(race)
    writer, = wait_for(lambda: contenders(1), 'first visitor not blocked', seconds=10)
    assert writer[1:3] == ['relation', str(owner)]
    second = start(race)
    pair = wait_for(lambda: contenders(2), 'second visitor not blocked', seconds=10)
    pair.remove(writer)
    peer, = pair
    assert peer[1:3] == ['transactionid', writer[0]]
    if registration:
        assert writer[3].startswith('SELECT hydra_realization_registration.') and peer[3] == writer[3]
    else:
        assert writer[3].startswith('DO $append$') and peer[3].startswith("SELECT 'matched'")
    during = read_evidence(lab.read_rows)
    pending, = during['lanes']['a']['ledger']
    assert pending[:11] == [a.run_id, 0, 'succeeded', 3, 3, 0, False, 1, None, None, True]
    assert pending[12] == original[12] and during['builds'] == [grant]
    assert child in during['children'] and [c[1] for c in during['children']] == ([1001] if registration else [1001, 1])
    print(f'H10 {gate}: two TLS waiters, prefix retained, pending selection, children={len(during["children"])}', flush=True)
    if polling:
        # Both scans are inside the pass and must finish it. Neither
        # may start a follow-up before we inspect committed delivery.
        first.terminate()
        second.terminate()
        assert contenders(2) and first.poll() is None and second.poll() is None
    if unavailable:
        # Park both scans *after* their last ordinary trigger lookup, but
        # before either can inspect the child to classify a lost race.
        cursor = barrier('ledger_a', 'hydra_resource_reserved.trigger_cursor', 'SHARE', 'cursor-gate')
    release((owner, holder))
    if unavailable:
        blocked = wait_for(lambda: relation_waiters(cursor[0], 'ledger_a', 2),
                           'missing cursor comparisons', seconds=8)
        assert all(q.startswith('WITH locked AS MATERIALIZED') and
                   (rel, lock) == ('hydra_resource_reserved.trigger_cursor', 'RowExclusiveLock')
                   for _, q, rel, lock in blocked)
        proof = barrier('source_a', 'hydra_jobset_run_registry.runs', 'ACCESS EXCLUSIVE', 'proof-gate')
        release(cursor)
        if mode == 'poll':
            # On the old baseline no follow-up is attempted. On new builds
            # require a real bounded page read over TLS before cancelling it.
            [lookup] = wait_for(lambda: relation_waiters(proof[0], 'source_a', 1),
                                'missing verification read', seconds=8)
            pid, query, relation, lock = lookup
            assert (relation, lock) == ('hydra_jobset_run_registry.runs', 'AccessShareLock')
            assert query.startswith("SELECT encode(trigger_id, 'hex')")
            assert 'invocation > 0 AND invocation <= 1' in query and 'ORDER BY invocation LIMIT 1' in query
            assert sql(f"SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE pid={pid} "
                       f"AND {proof[0]}=ANY(pg_blocking_pids(pid))") == 't'
            print('H10: cancelled bounded TLS lookup of invocation 1 after the cursor barrier', flush=True)
    replies = [proc.communicate(timeout=15) for proc in (first, second)]
    if unavailable:
        release(proof)

    # Inspect *before* another visit, trigger replay or scheduling pass can
    # repair anything. Both histories and the citation must already agree.
    after = read_evidence(lab.read_rows)
    expected = {r.run_id: (r.lane, r.trigger_id) for r in (a, b)}
    _, holds = exact_evaluations(after, expected, None, prefixes='ab', prefix='prefix')
    assert not holds and after['builds'] == [grant] and child in after['children']
    assert after['lanes']['a']['ledger'][0][12][:1] == original[12]
    assert after['lanes']['b'] == before['lanes']['b']
    assert all(c in after['children'] for c in during['children'])
    advanced = int(lab.read_rows('ledger_a', revision))
    assert advanced == initial + 1, (initial, advanced)
    ours, = [item for item in after['children'] if item[1] == a.run_id]
    reason = ('PostgreSQL query failed (SQLSTATE P0001): stale or unauthorized checkpoint'
              if registration else 'changed pending selection')
    results = check_visits([(p.returncode, *reply) for p, reply in zip((first, second), replies)],
                           mode, reason, ours[0], unavailable)
    print(f'H10 {case}: {results}, cursor {initial} -> {advanced}, exact two children before retry; '
          f'A={ours[0]}:0, {reason}', flush=True)
    run(roster)
    assert read_evidence(lab.read_rows) == after
    run(scheduler)
    placed = read_evidence(lab.read_rows)
    assert placed['lanes'] == after['lanes'] and placed['children'] == after['children']
    grants = placed['builds']
    assert len(grants) == 2 and grant in grants and {g[0] for g in grants} == {c[0] for c in after['children']}
    assert {(g[7], g[4]) for g in grants} == {(19, 81), (20, 82)}
    assert all(g[1:4] == [0, 'pending', g[4]] and g[5:7] == [0, True] and g[8:12] == [None] * 4 for g in grants)
    wake_workers(fleet)
    a.replay()
    b.replay()
    run(scheduler)
    assert read_evidence(lab.read_rows) == placed
    print(f'H10 {case}: exact replay, original grant intact, two unclaimed placements, simulated scale-up', flush=True)
