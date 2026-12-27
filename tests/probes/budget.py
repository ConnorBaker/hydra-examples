"""H15 probes for one fresh shared PostgreSQL fixture, never a deployment.

The default trial keeps the original nine-request race. Run the short probes
in separate fixtures: neither the issuer nor the race gates the roster test.
The fixture owns the processes and releases both producer barriers in finally.
Observation reports known blockers; only strict runs are acceptance tests.
"""
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from threading import Barrier


POLICY = dict(pool='evaluators', resourceLimits=[dict(name='cpu', maximum=8)], maxPerLane=None)
EMPTY = dict(a=frozenset(), b=frozenset())
CLEAR = dict(a=0, b=0)


def inspection(text):
    def unique(pairs):
        obj = dict(pairs)
        assert len(obj) == len(pairs), 'ambiguous inspection'
        return obj

    report = json.loads(text, object_pairs_hook=unique)
    assert all(report[k] == v for k, v in POLICY.items()), report
    return report


def database_digests():
    # read_evidence covers jobs, attempts and grants but not all cursor or
    # group state. Stabilize pg_dump 18's psql guard on these disposable DBs.
    def digest(db):
        dump = subprocess.check_output(['pg_dump', '--no-owner', '--restrict-key=hydraReview', db], timeout=20)
        return sha256(dump).digest()
    return {db: digest(db) for db in 'source_a source_b ledger_a ledger_b journal_a journal_b managed'.split()}


def expected_visits(previous, retained, ids):
    # The current cut cannot grow. Finish it before the first visit to the
    # extended roster. Check twelve further advances, not just the newcomer.
    assert ids == sorted(set(ids)) and previous in ids and retained == ids[-2]
    assert previous <= retained
    return ids[ids.index(previous) + 1:-1] + ids * (12 // len(ids) + 2)


def pending_attempts(evidence, jobs, full):
    # Inspect *all* physical attempts, not just those already at prefix one.
    # Even a Begin without a first report for the ninth request is a failure.
    assert not evidence['children'] and not evidence['builds']
    assert not evidence['lanes']['b']['attempts']
    for lane in 'ab':
        data = evidence['lanes'][lane]
        assert [r[:2] for r in data['runs']] == [[j.run_id, j.trigger_id] for j in jobs if j.lane == lane]
        assert not data['successors']
        assert [r[0] for r in data['ledger']] == sorted(full[lane]), 'unexpected evaluation ledger entry'
    attempts = evidence['lanes']['a']['attempts']
    held = full['a'] | full['b']
    assert [r[:5] for r in attempts] == [[rid, 0, False, 1, None] for rid in sorted(held)]
    for row in attempts:
        [(ordinal, raw)] = row[5]
        assert ordinal == 0 and json.loads(bytes.fromhex(raw))['attrPath'] == ['ci', 'prefix']
    return {row[0] for row in attempts}


@dataclass(kw_only=True)
class BudgetTrial:
    work: Path
    receipts: dict
    authority: str
    record: dict
    cfg_files: dict
    reconciler_bin: str
    issuer_bin: str
    refuse: Callable
    nix_cfg: Callable
    read_rows: Callable
    evidence: Callable
    exact_evaluations: Callable
    submit_run: Callable
    wait_for: Callable
    hosts: bool
    case: str = 'trial'
    lane: str = 'a'
    size: int | None = None
    pooled: bool = True
    strict: bool = False
    blockers: list = field(default_factory=list, init=False)
    histories: dict = field(default_factory=dict, init=False)

    def blocker(self, detail):
        self.blockers.append(detail)
        print('H15: BLOCKER:', detail, flush=True)

    def run(self):
        if not __debug__:
            raise RuntimeError('H15 requires Python assertions')
        assert self.lane in ('a', 'b') and self.case in ('trial', 'roster', 'receiver', 'backlog')
        assert all(type(flag) is bool for flag in (self.pooled, self.strict, self.hosts))
        assert self.pooled or self.case in ('roster', 'receiver')
        if self.case == 'roster':
            assert type(self.size) is int and self.size in (2, 3, 4)
        else:
            assert self.size is None
        mode = 'strict' if self.strict else 'observation'
        print(f'H15: {mode} {self.case} lane={self.lane} size={self.size} '
              f'pooled={self.pooled} hosts={self.hosts}', flush=True)
        self.prepare()
        if self.case == 'receiver':
            self.first_batch(1)
        else:
            self.check(EMPTY, CLEAR)
            if self.case == 'trial':
                self.race()
            elif self.case == 'roster':
                self.roster()
            else:
                # A known waiting request without depending on starvation,
                # producer timing or even one successful roster visit.
                jobs = self.submit(self.lane, 1, 2)
                self.check_starts(jobs, set())
        if self.strict and self.blockers:
            raise AssertionError('H15 strict: ' + '; '.join(self.blockers))
        print(f'H15: {mode} {self.case} completed; blockers={len(self.blockers)}', flush=True)

    def prepare(self):
        for lane in 'ab':
            receipt = self.receipts[lane]
            q = receipt['managedWarmQueue']
            assert receipt.get('reserveWhileCold', False) is (not self.hosts) and receipt['scalerElection']
            assert q['evaluator']['resourceLimits'] == POLICY['resourceLimits']
            assert q['rule']['authority'] == self.authority
            self.histories[lane] = q['evaluator']['ledgerHistory']
            if self.pooled:
                assert q['evaluationGroupBudget'] == POLICY
                for change in (None, dict(POLICY, pool='other'), dict(POLICY, maxPerLane=4)):
                    wrong = deepcopy(self.record)
                    pins = wrong['receipt_' + lane]['managedWarmQueue']
                    if change is None:
                        del pins['evaluationGroupBudget']
                    else:
                        pins['evaluationGroupBudget'] = change
                    self.refuse('Desired configuration', saved=wrong)
            else:
                assert 'evaluationGroupBudget' not in q
            (self.work / f'{lane}.nix.release').unlink()
            (self.work / f'{lane}.nix.done').touch()
            (self.work / f'{lane}.nix').write_text('budget-' + lane)
        assert len(set(self.histories.values())) == 2

    def reconcile(self, lane, action):
        cmd = [self.reconciler_bin, action, str(self.cfg_files[f'reconcile-{lane}.json'])]
        result = subprocess.run(cmd, text=True, capture_output=True, timeout=20)
        assert result.returncode == 0, result
        return result.stdout.strip()

    def visit(self, lane):
        return self.reconcile(lane, '--visit-roster')

    def local(self, lane):
        # LEFT JOIN: a held slot without its proposal must not disappear.
        rows = self.read_rows('ledger_' + lane, '''
            SELECT json_build_array(request_id, generation, operation, g.assignment,
                g.claimant, s.charges, convert_from(g.descriptor,'UTF8')::json->'demand')
            FROM hydra_resource_reserved.slot_grants s
            LEFT JOIN hydra_resource_reserved.recoverable_grants g USING(request_id,generation,operation)
            WHERE s.held''').splitlines()
        ids = set()
        for row in rows:
            rid, *charge = json.loads(row)
            assert charge == [0, 3, 0, 4, [1], [dict(name='cpu', units=1)]], (lane, rid, charge)
            ids.add(rid)
        assert len(ids) == len(rows), (lane, rows)
        return ids

    def prefixes(self):
        return {int(r) for r in self.read_rows('journal_a',
            'SELECT invocation FROM hydra_evaluation_journal.attempts '
            'WHERE number=0 AND NOT prelaunch AND next_ordinal=1 AND outcome IS NULL').splitlines()}

    def check(self, expected, queued):
        for lane in 'ab':
            held = self.local(lane)
            assert held == expected[lane], (lane, held, expected)
        if not self.pooled:
            return
        views = {}
        for lane in 'ab':
            snapshot = inspection(self.reconcile(lane, '--inspect-group-evaluation-budget'))
            obs = {row['jobset']: row for row in snapshot['enrolledLanes']}
            assert len(snapshot['enrolledLanes']) == 2 and set(obs) == set('ab')
            views[lane] = {name: obs[name]['queuedRegistrations'] for name in 'ab'}
            for name, ids in expected.items():
                assert obs[name]['heldCount'] == len(ids) and obs[name]['ledgerHistory'] == self.histories[name]
                assert obs[name]['usedUnits'] == [dict(name='cpu', units=len(ids))]
            used = sum(map(len, expected.values()))
            assert snapshot['usedUnits'] == [dict(name='cpu', units=used)]
            assert snapshot['availableUnits'] == [dict(name='cpu', units=8-used)]
            grants = snapshot['heldGrants']
            assert used == len(grants) <= 8
            assert {(g['id']['ledgerHistory'], int(g['id']['request'])) for g in grants} == {
                (self.histories[name], rid) for name, ids in expected.items() for rid in ids}
            assert all(g['held'] is True and g['id']['generation'] == '0' and g['id']['operation'] == '3'
                       and g['claimant'] == '4' and type(g['assignment']) is int and g['assignment'] == 0
                       and g['swappingFrom'] is None
                       and g['demand'] == [dict(name='cpu', units=1)] for g in grants)
        print('H15: backlog expected', {k: queued[k] for k in 'ab'}, 'from A/B', views['a'], views['b'], flush=True)
        for reader, view in views.items():
            for lane, actual in view.items():
                # Only an explicit null may stand for an unavailable peer
                # reader. Never accept an absent key or an unmeasured local count.
                if reader != lane and actual is None:
                    continue
                assert type(actual) is int, (reader, lane, actual)
                if reader != lane and actual == 0 and queued[lane]:
                    self.blocker(f'{reader} reports zero for {lane} with {queued[lane]} queued')
                else:
                    assert actual == queued[lane], (reader, view, queued)

    def submit(self, lane, start, end):
        jobs = [self.submit_run(lane, f'budget-{lane}-{i}') for i in range(start, end)]
        assert [j.run_id for j in jobs] == [i + (1000 if lane == 'b' else 0) for i in range(start, end)]
        return jobs

    def first_batch(self, count):
        # No cache access: neither the unknown nor the registered trigger has
        # a realization. The issuer gets the original queue, including policy.
        folder = self.work / 'budget-receiver'
        folder.mkdir()
        profile = self.work / 'recovery-budget.json'
        receipt = self.receipts[self.lane]
        receiver = self.nix_cfg('recoveryConfig', dict(receipt=receipt, cacheBucket='hydra-fleet-cache',
            region='us-east-2', trustedPublicKey='hydra-test-1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
            directory=str(folder.resolve())))
        assert receiver['managedWarmQueue'] == receipt['managedWarmQueue']
        profile.write_text(json.dumps(receiver))

        def lookup(trigger, expected, registered):
            prior = self.evidence()
            assert not prior['children'] and not prior['builds']
            assert not any(data['attempts'] for data in prior['lanes'].values())
            assert [row[:2] for row in prior['lanes'][self.lane]['runs']] == registered
            before = database_digests()
            result = subprocess.run([self.issuer_bin, '--recover-published-from-cache', str(profile), trigger],
                                    text=True, capture_output=True, timeout=15)
            assert result.returncode == 1 and not result.stdout and not list(folder.iterdir()), result
            assert profile.read_text() == json.dumps(receiver)
            assert self.evidence() == prior and database_digests() == before, 'receiver changed durable state'
            error = result.stderr.strip()
            if self.pooled and error == 'uncaught exception: unsupported grouped issuer field: evaluationGroupBudget':
                self.blocker(f'cold receiver rejects evaluationGroupBudget before lookup: {trigger}; '
                             'unchanged evidence and seven dumps')
            else:
                assert error == 'uncaught exception: ' + expected, result
                print(f'H15: {trigger}: {expected}; unchanged evidence and seven dumps', flush=True)

        lookup('not-submitted', 'missing scheduled trigger', [])
        jobs = self.submit(self.lane, 1, count + 1)
        lookup(jobs[0].trigger_id, 'missing grouped realization', [[j.run_id, j.trigger_id] for j in jobs])
        return jobs

    def check_starts(self, jobs, held):
        # A moving cursor or even a held grant isn't a Start. Match physical
        # attempt zero and the unrelated prefix to the registered invocation.
        self.wait_for(lambda: self.prefixes() == held, 'prefixes inconsistent with holds', seconds=8)
        evidence = self.evidence()
        started = pending_attempts(evidence, jobs, EMPTY | {self.lane: held})
        expected = {j.run_id for j in jobs}
        assert started <= expected
        waiting = expected - started
        print('H15:', self.lane, 'Starts', sorted(started), 'free', 8 - len(held),
              'waiting', sorted(waiting), flush=True)
        self.check(EMPTY | {self.lane: held}, CLEAR | {self.lane: len(waiting)})
        return waiting

    def roster(self):
        assert self.size is not None
        jobs = self.submit(self.lane, 1, self.size + 1)

        def cursors():
            return json.loads(self.read_rows('ledger_' + self.lane, """
                SELECT json_build_array(t.revision, convert_from(t.marker,'UTF8')::json->1, r.revision,
                    (convert_from(r.marker,'UTF8')::json->>1)::json->>'nextSource')
                FROM hydra_resource_reserved.trigger_cursor t, hydra_resource_reserved.registration_cursor r"""))

        first = cursors()
        print('H15: initial trigger revision/position, registration revision/next source:', first, flush=True)
        held = set()
        first_full = None
        for turn in range(12 * self.size):
            rid = jobs[turn % self.size].run_id
            reply = self.visit(self.lane).splitlines()[0]
            assert reply == f'invocation {rid} advanced', reply
            trigger, position, registration, source = cursors()
            assert trigger == first[0] + turn + 1 and list(map(int, position)) == [rid, jobs[-1].run_id], position
            active = self.local(self.lane)
            assert held <= active, (held, active)
            held = active
            if first_full is None and len(held) == len(jobs):
                first_full = turn + 1
            print('H15: visit', turn + 1, reply, 'cursors', trigger, position, registration, source,
                  'held', sorted(held), flush=True)
        print('H15: 12 complete cycles; first full set of holds at visit', first_full, flush=True)
        waiting = self.check_starts(jobs, held)
        if waiting:
            self.blocker(f'{self.lane} waiting at spare capacity after 12 cycles: {sorted(waiting)}')
            # A matched unpooled run and the odd-sized control must always
            # work. Observation isn't permission to lose either control.
            assert self.pooled and self.size in (2, 4) and held, waiting

    def placements(self, final, jobs):
        lanes = {job.run_id: job.lane for job in jobs}
        expected = []
        for child, invocation, *_ in final['children']:
            rule = self.receipts[lanes[invocation]]['managedWarmQueue']['rule']
            expected.extend([child, 0, int(p['operation'])] for p in rule['placements'])
        rows = self.read_rows('managed', """
            SELECT json_build_array(request_id, generation, operation, scope, encode(sha256(evidence),'hex'))
            FROM hydra_resource_reserved.proposal_enrollment ORDER BY request_id,generation,operation""")
        actual = [json.loads(line) for line in rows.splitlines()]
        assert expected and [row[:3] for row in actual] == sorted(expected), 'missing or extra enrolled placement'
        return actual

    def race(self):
        def fill(lane, ids):
            def ready():
                self.visit(lane)
                return self.local(lane) == ids and ids <= self.prefixes()
            self.wait_for(ready, f'{lane}: did not start {ids}', seconds=45)

        first = self.lane
        second = 'b' if first == 'a' else 'a'
        jobs = self.first_batch(5)
        five = {j.run_id for j in jobs}
        fill(first, five)
        self.check(EMPTY | {first: five}, CLEAR)
        print(f'H15: {first.upper()} borrowed a fifth unit with {second.upper()} idle; three units available', flush=True)
        jobs += self.submit(second, 1, 3)
        two = {j.run_id for j in jobs if j.lane == second}
        fill(second, two)
        self.check({first: five, second: two}, CLEAR)
        contenders = self.submit(first, 6, 7) + self.submit(second, 3, 4)
        jobs += contenders

        def round_trip():
            # Restart the real CLI each time. Both independent ledgers contend
            # for the last unit; neither can decide from its local count alone.
            start = Barrier(2, timeout=10)
            def drive(lane):
                start.wait()
                return self.visit(lane)
            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(drive, 'ab'))

        expected = {}
        rounds = 12
        for lane in 'ab':
            position = self.read_rows('ledger_' + lane, """
                SELECT convert_from(marker,'UTF8')::json->1 FROM hydra_resource_reserved.trigger_cursor""")
            previous, retained = map(int, json.loads(position))
            ids = [j.run_id for j in jobs if j.lane == lane]
            expected[lane] = expected_visits(previous, retained, ids)
            rounds = max(rounds, 12 + retained - previous)
        for turn in range(rounds):
            for lane, reply in zip('ab', round_trip()):
                rid = expected[lane][turn]
                assert reply.splitlines()[0] == f'invocation {rid} advanced', (lane, turn, rid, reply)
            assert len(self.local('a') | self.local('b')) <= 8
        full = {lane: self.local(lane) for lane in 'ab'}
        active = full['a'] | full['b']
        assert len(active) == 8 and five | two <= active and len(active & {j.run_id for j in contenders}) == 1, full
        self.wait_for(lambda: self.prefixes() == active, 'held producer missing')
        winner, waiting = (first, second) if contenders[0].run_id in active else (second, first)
        all_ids = {lane: {j.run_id for j in jobs if j.lane == lane} for lane in 'ab'}
        assert all(full[lane] <= all_ids[lane] for lane in 'ab')
        self.check(full, CLEAR | {waiting: 1})
        before = self.evidence()
        pending_attempts(before, jobs, full)
        for job in jobs:
            job.replay()
        self.check(full, CLEAR | {waiting: 1})
        assert self.evidence() == before
        print('H15: eighth unit to', winner, 'ninth queued on', waiting, 'across repeated process replacements', flush=True)
        (self.work / f'{winner}.nix.release').touch()
        def admitted():
            round_trip()
            return not self.local(winner) and self.local(waiting) == self.prefixes() == all_ids[waiting]
        self.wait_for(admitted, 'freed capacity not borrowed', seconds=45)
        self.check(EMPTY | {waiting: all_ids[waiting]}, CLEAR)
        (self.work / f'{waiting}.nix.release').touch()
        def settled():
            round_trip()
            return not (self.local('a') or self.local('b')) and self.read_rows('managed',
                'SELECT count(*) FROM hydra_realization_registration.bindings').strip() == '9'
        self.wait_for(settled, 'incomplete delivery after release', seconds=45)
        self.check(EMPTY, CLEAR)
        final = self.evidence()
        chosen, charges = self.exact_evaluations(final, {j.run_id: (j.lane, j.trigger_id) for j in jobs},
                                                None, shared=True, prefixes='ab', prefix='prefix')
        assert not charges and not final['builds']
        assert chosen == {j.run_id: '/nix/store/' + '1' * 32 + f'-fleet-budget-{j.lane}.drv' for j in jobs}
        enrolled = self.placements(final, jobs)
        for job in jobs:
            job.replay()
        # A new reconciliation can repair evidence. Check before AND after it.
        for visit in (False, True):
            if visit:
                round_trip()
            self.check(EMPTY, CLEAR)
            assert self.evidence() == final and self.placements(final, jobs) == enrolled
        print('H15: ninth admitted after release; nine exact children and replays; no local or common charges', flush=True)
