"""Compare Hydra's Dec 24 draft and committed SQL in a fresh local PostgreSQL 18.

This is a diagnostic, not a packaged Hydra test. Refuse changed SQL instead
of attributing results to different code. Read from a trusted local checkout.
"""
from hashlib import sha256
from pathlib import Path
import argparse
import json
import subprocess

from runpy import run_path


runner = run_path(str(Path(__file__).with_name('diagnose.py')))
BASELINE, CANDIDATE = runner['BASELINE'], runner['CANDIDATE']
output, cluster = runner['output'], runner['cluster']


QUEUE = Path('packages/control/queue/implementations/postgres/HydraQueuePostgres')
GROUP = Path('packages/control/elasticity/implementations/scheduler-postgres/'
             'HydraElasticitySchedulerPostgres/WarmPool/PostgresHostGroup.lean')
POOL = Path('packages/storage/completion/implementations/postgres/HydraCompletionPostgres/ResourceReserved.lean')
PROOF = 'host-terminated:ec2:i-0022:claimant-22:proof-22'


def extract(text, start, end):
    if text.count(start) != 1 or end not in text.split(start)[1]:
        raise ValueError(f'Review changed source before testing: {start}')
    return text.split(start)[1].split(end)[0]


def checked(text, digest):
    if sha256(text.encode()).hexdigest() != digest:
        raise ValueError(f'Review changed source before testing: expected {digest}')
    return text


def render(text, **bindings):
    for key, value in bindings.items():
        text = text.replace('{' + key + '}', str(value))
    text = text.replace('{table}', 'hydra_resource_reserved')
    assert '{' not in text and '}' not in text
    return text


def statements(repo):
    def source(path, rev=CANDIDATE):
        return output('git', '-C', repo, 'show', f'{rev}:{path}')

    def ddl(src, table):
        prefix = 'CREATE TABLE {table}.' + table + ' ('
        return render(prefix + extract(src, prefix, ';') + ';')

    material = QUEUE / 'NamedEvaluationMaterialization'
    cursor = checked(ddl(source(material.with_suffix('.lean')), 'report_cursor'),
                     '590b99bcc3d7d5bedae69b2a6f1824ec5caf68d78f84cf631acd68a68f2aa72b')
    successors = checked(ddl(source(material / 'Successor.lean'), 'report_successors'),
                         '2d1bbeff66dc9bb7bffd7064c2e3c68013a6478f85c0ab178c40769ab9ab5a97')
    src = source(material / 'Reconcile.lean')
    query = checked(extract(src, 'let verifiedTransfer ← link.tx s!"', '" true'),
                    '775cd452161e829cb8e20655e019a3c6a4f6c81a01be8505d4833019ab8f5a79')
    # Preserve the uncommitted, ambiguous version as a negative control.
    draft = checked(query.replace('s.request_id = {g.call.key.request} AND s.generation = {g.call.key.generation}\n'
                                  '      AND s.predecessor', '{parent} AND s.predecessor'),
                    'ca6ff1cbf504fac71a5f21004f3fce4d9725dda97664f88367145d1939703684')
    parent = extract(source(QUEUE / 'Cursor.lean'), 'public def parentKey (k : Key) : String :=\n  s!"', '"')
    assert parent == 'request_id = {k.request} AND generation = {k.generation}'

    def lookup(committed=True, request=13, generation=0, successor=4):
        return render(query if committed else draft, parent=parent, **{
            'k.request': request, 'k.generation': generation,
            'g.call.key.request': request, 'g.call.key.generation': generation,
            'g.call.operation': 3, 'succCall.operation': successor})

    def recovery(text, pool, never=False):
        lock = extract(pool, 'public def lock := s!"', '"')
        sql = extract(text, 'let retiredJson ← tx s!"', '" false\n  let retiredObj ←')
        flag = str(never).lower()
        mode = 'never-admitted' if never else 'host-termination'
        return render(sql, **{
            'Hydra.Completion.ResourceReservedPostgres.lock': lock,
            'cfg.history': '11' * 16, 'cfg.wireHistory': '22' * 32, 'cfg.scope': '33' * 32,
            'scaler.epoch': 5, 'claimant': 22, 'modeHex': mode.encode().hex(),
            'evHex': (mode if never else PROOF).encode().hex(), 'neverBool': flag,
            'if neverAdmitted then "true" else "false"': flag, 'allowDrainBool': 'true',
        })

    old = checked(recovery(source(GROUP, BASELINE), source(POOL, BASELINE)),
                  'cbbb50bec75c654105e5a94876f7bcd62812b3d7cf3f935e1973b783dc09cfec')
    group, pool = source(GROUP), source(POOL)
    new = checked(recovery(group, pool),
                  '77078b3fb52251c3998ebe4e5b85d404e0135006ae21dd527e77754d9f1cc477')
    never = checked(recovery(group, pool, True),
                    'b4bda68f3ee5477849922bb15087dd7dc98401c54827f26c951f065ff32df45d')
    return cursor, successors, lookup, old, new, never


def database(name):
    subprocess.run(['createdb', name], check=True, timeout=15)

    def sql(statement, error=False):
        p = subprocess.run(['psql', '-XAtq', '-v', 'ON_ERROR_STOP=1', '-v', 'VERBOSITY=verbose',
                            '-d', name, '-c', statement], capture_output=True, text=True, timeout=15)
        if error:
            assert p.returncode and '42702:' in p.stderr and '"request_id" is ambiguous' in p.stderr, p.stderr
            return p.stderr.splitlines()[0]
        if p.returncode:
            raise RuntimeError(p.stderr)
        return p.stdout.strip()

    sql('CREATE SCHEMA hydra_resource_reserved; ALTER DATABASE ' + name +
        ' SET search_path = hydra_resource_reserved, public')
    return sql


def transfer(cursor, successors, lookup):
    sql = database('successor')
    sql('''CREATE TABLE recoverable_grants(request_id numeric(20,0), generation numeric(20,0),
           operation numeric(20,0), PRIMARY KEY(request_id,generation,operation));
           INSERT INTO recoverable_grants VALUES (13,0,3),(13,0,4)''')
    sql(cursor + successors)
    sql("""INSERT INTO report_cursor(request_id,generation,operation) VALUES(13,0,3);
           INSERT INTO report_successors VALUES(13,0,3,4,'abc')""")
    print('Draft only (negative control):', sql(lookup(False), error=True))
    assert sql(lookup()) == 't'
    for wrong in ({'request': 14}, {'generation': 1}, {'successor': 5}):
        assert sql(lookup(**wrong)) == 'f'
    print('Committed H12: exact match; different request, generation and successor rejected')


def incident(name, first, retry, *, busy=False):
    sql = database(name)
    # Only supporting columns touched by the transaction. The two recovery
    # tables, their triggers, election guard, lock and mutations come from Hydra.
    sql("""
    CREATE TABLE pool(singleton boolean PRIMARY KEY, lineage uuid, binding bytea);
    INSERT INTO pool VALUES(true,repeat('11',16)::uuid,'bound');
    CREATE TABLE warm_fleet AS SELECT *,decode(repeat('22',32),'hex') wire_history,
        decode(repeat('33',32),'hex') AS scope,5::numeric AS epoch,true AS elected FROM pool;
    CREATE TABLE warm_workers(claimant numeric PRIMARY KEY,instance bytea);
    INSERT INTO warm_workers VALUES(22,NULL);
    CREATE TABLE slot_grants(request_id numeric,generation numeric,operation numeric,held boolean);
    CREATE TABLE recoverable_grants(request_id numeric,generation numeric,operation numeric,assignment numeric,claimant numeric);
    CREATE TABLE recoverable_requests(request_id numeric,generation numeric,winning_operation numeric,state text);
    CREATE TABLE launches(request_id numeric,generation numeric,assignment numeric,state text,
        PRIMARY KEY(request_id,generation,assignment));
    CREATE TABLE warm_worker_admissions(claimant numeric);
    CREATE SCHEMA hydra_executor_directory;
    CREATE TABLE hydra_executor_directory.roles(claimant numeric,journal bytea);
    """)

    def grant(op):
        sql(f"""INSERT INTO slot_grants VALUES({op},0,{op},true);
            INSERT INTO recoverable_grants VALUES({op},0,{op},0,22);
            INSERT INTO recoverable_requests VALUES({op},0,{op},'pending')""")

    def observe():
        return json.loads(sql("""SELECT json_build_array(
            (SELECT convert_from(instance,'UTF8') FROM warm_workers WHERE claimant=22),
            (SELECT held FROM slot_grants WHERE operation=303),
            COALESCE((SELECT state FROM launches WHERE request_id=303),'no-launch'))"""))

    grant(301)
    grant(302)
    receipt = json.loads(sql(first))
    assert [i['operation'] for i in receipt['retired']] == ['301', '302'] and not receipt['reconciled']
    immediate = json.loads(sql(first))
    assert not immediate['retired'] and sorted(i['operation'] for i in immediate['reconciled']) == ['301', '302']
    sql('INSERT INTO warm_worker_admissions VALUES (22)')
    if name == 'never':
        replay = json.loads(sql(retry))
        assert replay['replayed'] and not replay['retired']
        print('H14 never-admitted exact retry after later closed admission: replayed, not refused')
        return
    sql("UPDATE warm_workers SET instance='worker-22-boot-2' WHERE claimant=22")
    if busy:
        grant(303)
    before = observe()
    assert before == ['worker-22-boot-2', True if busy else None, 'no-launch']
    receipt = json.loads(sql(retry))
    after = observe()
    print('H14', 'control' if first == retry else 'BLOCKER', name, before, '->', after)
    if first == retry:
        assert before == after and receipt['replayed'] and not receipt['retired']
        assert sorted(i['operation'] for i in receipt['reconciled']) == ['301', '302']
    else:
        assert not receipt['replayed'] and receipt['closedIdleGate']
        assert after == ([None, False, 'retired-unused'] if busy else [None, None, 'no-launch'])
        assert [i['operation'] for i in receipt['retired']] == (['303'] if busy else [])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path, help='trusted local Hydra Git repository with both commits')
    args = parser.parse_args()
    if not __debug__:
        parser.error('Do not disable assertions')
    cursor, successors, lookup, old, new, never = statements(args.repo.resolve())
    with cluster():
        transfer(cursor, successors, lookup)
        for label, initial in (('fresh', new), ('upgrade', old)):
            incident(label + '_idle', initial, new)
            incident(label + '_busy', initial, new, busy=True)
        incident('never', never, never)


if __name__ == '__main__':
    main()
