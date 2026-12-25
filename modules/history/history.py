"""Offline handover of two separately provisioned, externally fenced demo groups.

Read only the observer projections and exact GETs. Never send a POST to the
retiring gateway, or treat absence from a finite archive as permission to
submit to the new history. The application owns the ingress fence.
"""
import argparse
from copy import copy
import hashlib
import http.client
import json
import os
from contextlib import closing
from pathlib import Path
import re
import subprocess
import tempfile

from static_operator import (DELIVERY, LEDGERS, Operator, canonical, decode, digest,
                             journal_routes, matches, private, progress_witness, publish, read, require)


V1 = 'registration-v1'
V2 = 'registration-v2'


def sha(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def original(path):
    private(path)
    return path.read_bytes()


def handle(epoch, rid):
    require(type(rid) is int and rid > 0 and isinstance(epoch, str) and re.fullmatch('2[0-9]{1,39}', epoch),
            'missing or invalid original run handle')
    return f'{epoch}/{rid}'


class Observer:
    """Same read-only views as verify-settled, using a dedicated service file."""
    def __init__(self, state):
        services = state / 'observer.conf'
        private(services)
        self.env = dict(PATH=os.environ['PATH'], PGSERVICEFILE=str(services.absolute()),
                        PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=10000',
                        PGCONNECT_TIMEOUT='10')

    def output(self, command, timeout):
        # No ambient ~/.pgpass. libpq warns for a non-regular file such as
        # /dev/null; use an empty private file for the lifetime of this read.
        with tempfile.NamedTemporaryFile() as empty:
            env = dict(self.env, PGPASSFILE=empty.name)
            return decode(subprocess.check_output(command, text=True, env=env, timeout=timeout))

    def query(self, db, sql):
        return self.output(['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1',
                            '-d', 'service=' + db, '-c', sql], timeout=30)

    def observe(self, phase):
        if phase in ('balances', 'delivery'):
            return {db: self.query(db, f'SELECT row_to_json(b) FROM fleet_evidence.{phase} b')
                    for db in (LEDGERS if phase == 'balances' else DELIVERY)}
        return self.output(['observe-static-fleet', phase], timeout=120)


class History(Operator):
    # Reuse the static operator's progress, balance and full delivery checks.
    # No role transport, privilege to install, or checkpoint advancement.
    def __init__(self, state, stream):
        private(state, directory=True)
        self.io = Observer(state)
        self.completed = state / 'completed.json'
        self.eks = state / 'fleet-receipts.json'
        self.progress = state / 'progress.json'

        def present(path):
            return path.exists() or path.is_symlink()

        if present(self.eks):
            self.progress = state / 'eks-floor.json'
            foreign = ('completed.json', 'progress.json')
        else:
            foreign = ('eks-floor.json', 'fleet-roster.started', 'fleet-roster.complete')
        require(not any(present(state / name) for name in (*foreign, 'fleet-receipts.pending.json')),
                'mixed or incomplete installation records')
        self.stream = stream

    def installation(self):
        roster = self.io.observe('roster')
        if self.progress.name == 'progress.json':
            saved = decode(read(self.completed))
            require(matches(saved['roster'], roster), 'roster differs from checkpoint')
            return saved
        # Same bytes as roster_sha in installation.sh, including the newline
        # from the here-string. Never infer a missing witness from live state.
        raw = original(self.eks)
        record = decode(raw)
        intent = read(self.eks.with_name('fleet-roster.started')).removesuffix('\n')
        done = read(self.eks.with_name('fleet-roster.complete')).removesuffix('\n')
        scopes = json.dumps(roster, separators=(',', ':')) + '\n'
        require(type(record['version']) is int and record['version'] in (1, 2) and digest(intent)
                and done == ':'.join((hashlib.sha256(raw).hexdigest(), intent, sha(scopes))),
                'mismatched EKS receipt or roster witnesses')
        return dict(record=record, roster=roster, witness=done)

    def checkpoint_eks(self):
        # One-time export from an independently trusted, frozen backup.
        # Never mint or advance a missing static operator progress floor.
        require(self.progress.name == 'eks-floor.json', 'expected a witnessed EKS installation')
        saved = self.installation()
        bindings(saved['record'], self.io.observe('live'), self.stream)
        facts = self.io.observe('progress')
        if self.stream == V2:
            require(not any(facts.values()), 'target must be fresh and unused')
        # An accepted registration need not have a reservation yet. Audit
        # the candidate through the same read-only path as seal, including
        # exact progress and delivery, before consuming the create-only name.
        floor = progress_witness(saved, facts)
        with tempfile.TemporaryDirectory(dir=self.progress.parent) as tmp:
            candidate = copy(self)
            candidate.progress = Path(tmp) / self.progress.name
            publish(candidate.progress, floor)
            candidate.snapshot()
        publish(self.progress, floor)

    def snapshot(self):
        self._verified_progress = None
        saved = self.installation()
        live = self.io.observe('live')
        identities = bindings(saved['record'], live, self.stream)
        self._verified_progress = self.check_progress(saved)
        self.require_released()
        floor = self.require_delivery()
        require(matches(floor['facts'], self.io.observe('progress')), 'checkpoint must cover the entire drain')
        if self.stream == V2:
            require(not any(floor['facts'].values()), 'target must be fresh and unused')
        return dict(stream=self.stream, ids=identities, binding=sha(canonical([saved, live, floor])))

    def index(self):
        facts = decode(read(self.progress))['facts']
        rows_sql = "SELECT coalesce(json_agg(h ORDER BY id),'[]') FROM fleet_evidence.history h"
        winners = {}
        for row in self.io.query('managed', rows_sql):
            require(type(row['id']) is int and row['id'] not in winners and digest(row['drv']) and digest(row['output']),
                    'missing or duplicate winning build')
            winners[row['id']] = [row['drv'], row['output']]
        routes = {}
        for lane in 'ab':
            db = 'source_' + lane
            rows = self.io.query(db, rows_sql)
            require(sorted(r['fact'] for r in rows) == sorted(facts[db]), 'incomplete history inventory')
            tokens = routes[lane] = {}
            ids = set()
            for row in rows:
                token, rid = row['token'], row['id']
                require(row['jobset'] == ['demo', lane] and type(row['force']) is bool,
                        'unsupported jobset, restart or non-Boolean submission')
                require(digest(token) and token not in tokens and rid not in ids, 'ambiguous registration')
                ids.add(rid)
                tokens[token] = dict(force=row['force'], run=handle(row['epoch'], rid), winner=winners.pop(rid))
        require(not winners, 'unmatched winning builds')
        return routes


def bindings(record, live, stream):
    # The original installers must already have verified their records. Check
    # the immutable origins again against *both* the source and destination.
    # The receipt authorities identify primaries. The two physical journals
    # remain distinct and independently pinned, even with no successor yet.
    journal_routes(record)
    managed = live['managed']
    wire = managed['wireHistory']
    require(digest(wire) and wire == managed['history'] and managed['scope'] == managed['activation'],
            'changed executor history')
    ids = [wire, managed['ledgerHistory']]
    for i, lane in enumerate('ab'):
        observed = live['lanes'][lane]
        source, ledger = observed['source'], observed['ledger']
        journal = observed['journal']
        authority = journal['authority']
        receipt = record['receipt_' + lane]
        queue = receipt['managedWarmQueue']
        evaluator = queue['evaluator']
        allocation = evaluator['invocationRange']
        require(authority == record['authorities'][i] and matches(journal['epoch'], 0)
                and journal['target'] == ['journal_' + lane, evaluator['ledger']['serviceFile']],
                'wrong journal authority or target: ' + lane)
        require(receipt['project'] == 'demo' and queue['wireHistory'] == wire and queue['scope'] == managed['scope']
                and evaluator['registry']['service'] == 'source_' + lane
                and evaluator['ledger']['service'] == 'ledger_' + lane
                and allocation['owner'] == 'lane-' + lane
                and matches(source['allocation'], [allocation['owner'], allocation['ranges']]),
                'wrong installation or lane')
        ids.extend([authority, source['ledgerHistory']])
        kind, (parent, ((child, scope), rule)) = ledger['policy']
        require(kind == 'managed-first-report-group-v2' and scope == [wire, managed['scope']]
                and matches(rule, queue['rule']), 'changed evaluation policy')
        for registry, pool, policy, role in ((source, ledger, parent, 'evaluator'),
                                              (managed, managed, child, 'destination')):
            require(policy['stream'] == stream and policy['pool'] == pool['pool']
                    and policy['ledger'] == registry['ledgerHistory'] == pool['lineage']
                    and all(queue[role][k] == registry[k] for k in ('ledgerHistory', 'evaluationOrigin', 'realizationOrigin'))
                    and all(policy[k] == registry[k] for k in ('evaluationOrigin', 'realizationOrigin')),
                    'wrong stream or ledger origin')
    require(len(set(ids)) == len(ids) and all(ids), 'overlapping history identities')
    return ids


def archived_run(port, lane, key, winner):
    # Loopback only, with an independently pinned old gateway/tunnel. No
    # redirects, environment proxies, POST fallback, .latest or list paging.
    with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=15)) as conn:
        conn.request('GET', f'/api/v1/jobsets/demo/{lane}/runs/{key}')
        response = conn.getresponse()
        require(response.status == 200, 'old historical read failed')
        value = decode(response.read().decode())
    run = value['run']
    require(handle(value['epoch'], run['id']) == key and value['project'] == 'demo' and value['name'] == lane
            and run['status'] == run['evaluation']['status'] == 'succeeded' and len(run['builds']) == 1
            and run['builds'][0]['status'] == 'succeeded' and run['builds'][0]['reportedPath']
            and value['selections'] == [run['builds'][0]['selection']] == [{'name': ['ci', 'job'], 'output': 'out'}],
            'wrong or incomplete historical result')
    build = run['builds'][0]
    require([sha(build['derivationPath']), sha(build['reportedPath'])] == winner,
            'historical GET differs from the winning result')
    return value


def cutover(old, new, port):
    before = History(old, V1)
    source = before.snapshot()
    after = History(new, V2)
    target = after.snapshot()
    require(set(source['ids']).isdisjoint(target['ids']), 'target reuses original history')
    routes = before.index()
    archive = {lane: {r['run']: archived_run(port, lane, r['run'], r['winner']) for r in rows.values()}
               for lane, rows in routes.items()}
    # Independent snapshots detect drift, not concurrent writers. Keep both
    # sides fenced from the last checkpoint until the ingress switch.
    require(matches(source, before.snapshot()) and matches(routes, before.index()) and matches(target, after.snapshot()),
            'history changed during handover')
    return dict(format=1, source=source, target=target, routes=routes, archive=archive)


def route(data, lane, trigger, force):
    require(trigger and trigger.strip(), 'empty trigger')
    prior = data['routes'][lane].get(sha(trigger))
    if prior is not None:
        require(prior['force'] is force, 'conflicting old submission')
        record = data['archive'][lane][prior['run']]
        return dict(stream=V1, epoch=record['epoch'], receipt=dict(accepted=True, durable=True,
                                                                  replayed=True, runId=record['run']['id']))
    wire = data['target']['ids'][0]
    require(re.fullmatch(f'v2-{wire}-[a-zA-Z0-9_-]{{1,32}}', trigger), 'unknown or unqualified trigger; do not submit')
    return dict(stream=V2, wireHistory=wire, path=f'/api/v1/jobsets/demo/{lane}/trigger',
                payload=dict(triggerId=trigger, force=force))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    checkpoint = actions.add_parser('checkpoint-eks', help='export a floor from a trusted frozen EKS backup')
    checkpoint.add_argument('state', type=Path)
    checkpoint.add_argument('stream', choices=[V1, V2])
    for action in ('seal', 'verify', 'route', 'read'):
        command = actions.add_parser(action)
        command.add_argument('manifest', type=Path)
        if action != 'seal':
            command.add_argument('sha256', help='independently retained digest printed by seal')
        if action in ('seal', 'verify'):
            command.add_argument('old', type=Path)
            command.add_argument('new', type=Path)
            command.add_argument('old_port', type=int, help='loopback port of the original gateway')
        else:
            command.add_argument('lane', choices=['a', 'b'])
            if action == 'route':
                command.add_argument('trigger')
                command.add_argument('force', choices=['true', 'false'])
            else:
                command.add_argument('epoch')
                command.add_argument('run', type=int)
    args = parser.parse_args()
    if args.action == 'checkpoint-eks':
        History(args.state, args.stream).checkpoint_eks()
        return
    if args.action == 'seal':
        private(args.manifest.parent, directory=True)
        data = cutover(args.old, args.new, args.old_port)
        publish(args.manifest, data)
        print(sha(canonical(data)))
        return
    raw = original(args.manifest)
    require(hashlib.sha256(raw).hexdigest() == args.sha256, 'changed handover manifest')
    data = decode(raw)
    require(matches(data['format'], 1) and data['source']['stream'] == V1 and data['target']['stream'] == V2,
            'unsupported handover manifest')
    if args.action == 'verify':
        require(matches(data, cutover(args.old, args.new, args.old_port)), 'different handover')
        print(data['target']['ids'][0])
    elif args.action == 'route':
        print(canonical(route(data, args.lane, args.trigger, args.force == 'true')))
    else:
        print(canonical(data['archive'][args.lane][handle(args.epoch, args.run)]))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, OSError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        raise SystemExit(f'handover refused: {exc}') from None
