"""Observe H16 conditional replacement from independent PostgreSQL sessions on ca20fdf8d."""
import argparse
import select
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from textwrap import dedent, indent
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import diagnose

sys.path.pop(0)


def driver(repo):
    """Measure production route state at eligibility and pause at six transaction boundaries."""
    source = diagnose.output('git', '-C', repo, 'show',
                             diagnose.STAGED + ':lean-tests/control/HostGroupFencedActivation.lean')
    # The upstream callback returns true unconditionally. Read the same live route as
    # replanSetup (reserveWhileCold=false), before the hook closes and reopens 20.
    anchors = ('  let beforeSnap ←', '      discard <| drainGroupMember psql cfg 20',
               '      return true)', '      (fun _ => pure true) openPool')
    assert all(source.count(a) == 1 for a in anchors)
    source = source.replace(anchors[0], '''  let some peer := cfg.members.find? (·.claimant == 20)
    | throw (IO.userError "missing fallback member")
  let route : Hydra.Controller.NamedRealizationConsumer.Route :=
    { claimant := 20, host := peer.host, port := peer.port }
  let routeState := SchedulerPostgresHost.GroupFleet.groupRouteState tx fleet route
''' + anchors[0])
    source = source.replace(anchors[1], '      let eligible := (← routeState) == .serving\n' + anchors[1])
    source = source.replace(anchors[2], '''      check (eligible && (← routeState) == .disabled) "expected serving to disabled transition"
      return eligible)''')
    source = source.replace(anchors[3], '      (fun _ => do return (← routeState) == .serving) openPool')
    bridge = (HERE / 'fenced.lean.inc').read_text()
    checkpoint = bridge[bridge.index('      let checkpoint '):bridge.index('      IO.FS.writeFile')]
    for anchor, label in [('  let beforeSnap ←', 'original'), ('      return eligible)', 'pending'),
                          ('  let afterSnap ←', 'refused'), ('    let okRes ←', 'activated'),
                          ('    let pool20 ← Managed.reopen tx fleet 20\n    let claimed', 'transferred'),
                          ('\ndef main (args : List String)', 'claimed')]:
        assert source.count(anchor) == 1, anchor
        prefix = '    ' if label == 'claimed' else ' ' * (len(anchor) - len(anchor.lstrip()))
        call = f'{prefix}checkpoint "{label}"\n'
        if label == 'original':
            call = indent(dedent(checkpoint), prefix) + call
        source = source.replace(anchor, call + anchor)
    return source


class Snapshot(NamedTuple):
    fallback: tuple
    tables: dict
    grants: list
    launches: list
    target: tuple


def observe():
    import psycopg2

    with closing(psycopg2.connect(dbname='managed', user='lab', connect_timeout=5)) as db:
        db.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with db.cursor() as cur:
            cur.execute('SET LOCAL search_path TO hydra_resource_reserved')
            cur.execute("""SELECT opening_seq, activated, convert_from(instance, 'UTF8'),
                                  convert_from(activated_instance, 'UTF8'), activation_token
                           FROM warm_worker_activations JOIN warm_workers USING (claimant) WHERE claimant=20""")
            [gate] = cur.fetchall()
            # A pending fallback must not disable the still-held target. Retain the full
            # target gate, warm-worker and directory rows, not just the activated bit.
            cur.execute("""SELECT to_jsonb(a),to_jsonb(w),to_jsonb(d),convert_from(w.instance,'UTF8')
                           FROM warm_worker_activations a JOIN warm_workers w USING (claimant)
                           JOIN hydra_executor_directory.roles d USING (claimant)
                           WHERE claimant=19 AND d.journal=''::bytea AND a.activated
                             AND a.activation_token IS NOT NULL AND a.activated_instance=w.instance
                             AND d.worker=w.instance AND d.revision=a.activated_revision AND NOT d.draining
                             AND convert_from(d.host,'UTF8')=a.activated_host AND d.port=a.activated_port""")
            [target] = cur.fetchall()
            tables = {}
            for table in ('recoverable_requests', 'recoverable_grants', 'slot_grants', 'launches'):
                cur.execute(f'SELECT to_jsonb(t) FROM {table} t ORDER BY to_jsonb(t)')
                tables[table] = [row for row, in cur]
            cur.execute("""SELECT request_id,generation,operation,assignment,claimant,held,charges
                           FROM recoverable_grants FULL JOIN slot_grants USING (request_id,generation,operation)
                           ORDER BY operation""")
            grants = cur.fetchall()
            cur.execute("""SELECT request_id,generation,assignment,state,convert_from(instance,'UTF8')
                           FROM launches ORDER BY request_id,generation,assignment""")
            launches = cur.fetchall()
            return Snapshot(gate, tables, grants, launches, target)


def verify(states):
    original, pending, refused, activated, transferred, claimed = states
    old, new = 'worker-20-boot-1', 'worker-20-boot-2'
    assert original.target[3] == 'worker-19-boot-1'
    assert all(s.target == original.target for s in states)
    assert original.fallback[:4] == (2, True, old, old)
    assert pending.fallback[:4] == (3, False, old, None) and pending == refused
    assert activated.fallback[:4] == (4, True, new, new)
    assert activated.fallback == transferred.fallback == claimed.fallback
    tokens = {state.fallback[4] for state in (original, pending, activated)}
    assert len(tokens) == 3 and all(tokens)
    assert original.tables == pending.tables == activated.tables
    assert original.grants == pending.grants == activated.grants
    assert original.launches == pending.launches == activated.launches
    key = 2**63
    peer = [(key + 10, 0, 101, 0, 19, True, [1]), (key + 11, 0, 201, 0, 19, True, [1])]
    assert original.grants == [(key, 0, 81, 0, 19, True, [1]), *peer], original.grants
    assert original.launches == [(key + 10, 0, 0, 'claimed', 'worker-19-boot-1')]
    for index, state in enumerate(states):
        for table, rows in state.tables.items():
            unrelated = [row for row in rows if row['request_id'] != key]
            assert unrelated == [row for row in original.tables[table] if row['request_id'] != key], table
        [request] = [r for r in state.tables['recoverable_requests'] if r['request_id'] == key]
        assert request['generation'] == 0 and request['state'] == 'pending'
        assert request['winning_operation'] == (81 if index < 4 else 82)
    assert transferred.grants == claimed.grants == [(key, 0, 81, 0, 19, False, [1]), (key, 0, 82, 1, 20, True, [1]), *peer]
    retired = (key, 0, 0, 'retired-unused', None)
    assert transferred.launches == [retired, *original.launches]
    assert claimed.launches == [retired, (key, 0, 1, 'claimed', new), *original.launches]


def exercise(proc):
    states = []
    for step in ('original', 'pending', 'refused', 'activated', 'transferred', 'claimed'):
        assert select.select([proc.stdout], [], [], 90)[0], step
        message = proc.stdout.readline().strip()
        assert message == step, (step, message)
        states.append(observe())
        proc.stdin.write(step + '\n')
        proc.stdin.flush()
    result, _ = proc.communicate(timeout=90)
    assert proc.returncode == 0 and 'Case 1 replan race, expansion seeding, incomplete schema refusal' in result
    verify(states)
    print('H16 replan: pending reopen refused; original 19/81/0 and peer charges unchanged; '
          'activated replacement 20/82/1 claimed by worker-20-boot-2')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path, help='trusted local Hydra Git checkout')
    repo = parser.parse_args().repo.resolve()
    if not __debug__:
        parser.error('Do not disable assertions')
    tools = diagnose.library(repo, diagnose.STAGED)
    print(f'H16 candidate {diagnose.STAGED}, tools {tools}', flush=True)
    with diagnose.cluster() as (work, psql):
        services = work / 'services'
        with services.open('w') as settings:
            for name, db in [('h16_plain', 'plain'), ('h16_barrier', 'managed')]:
                subprocess.run(['createdb', db], check=True, timeout=20)
                settings.write(f'[{name}]\nhost={work}\nport=5432\ndbname={db}\nuser=lab\n')
        fixture = work / 'replan.lean'
        fixture.write_text(driver(repo))
        cmd = [tools / 'hydra-lean', '-DwarningAsError=true', '--run', fixture, psql, services, work / 'fleet']
        with subprocess.Popen(cmd, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                exercise(proc)
            finally:
                if proc.poll() is None:
                    proc.kill()


if __name__ == '__main__':
    main()
