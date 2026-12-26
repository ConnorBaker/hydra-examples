"""H15 controlled interleavings on a disposable cluster, published candidates only."""
import argparse
import json
import subprocess
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import diagnose

sys.path.pop(0)

DB = 'hydra_resource_reserved'

REVISIONS = {key: rev for rev in (diagnose.ACTIVATION, diagnose.STAGED) for key in (rev, rev[:9])}


def driver(repo, revision):
    src = diagnose.output('git', '-C', repo, 'show',
                          revision + ':lean-tests/gateways/SharedGroupEvaluationBudget.lean')
    probe = (HERE / 'takeover.lean.inc').read_text()
    if revision == diagnose.ACTIVATION:
        # The original API has no per-caller stage argument.
        assert probe.count(' "caller-1"') == 2 and probe.count(' "caller-2"') == 1
        probe = probe.replace(' "caller-1"', '').replace(' "caller-2"', '')
        probe = probe.replace('let hasTokens := true', 'let hasTokens := false')
    # Use the candidate's local grant and atomic swap fixtures verbatim.
    return (src[:src.index('/-!')] + src[src.index('open Lean Hydra'):src.index('private def grantLocalSuccessor')]
            + src[src.index('private def atomicLocalSwap'):src.index('private def expectFail')]
            + src[src.index('private def initLane'):src.index('private def runMain')]
            + probe)


def snapshot(psql, revision):
    def rows(db, query):
        return diagnose.output(psql, '-XAtq', '-vON_ERROR_STOP=1', '-d', db, '-c', query).strip().splitlines()

    policy, = rows('managed', f'SELECT resource_limits FROM {DB}.group_evaluation_pool')
    assert json.loads(policy) == [{'name': 'cpu', 'maximum': 4}], policy
    local = []
    for lane in ('a', 'b'):
        local.extend(rows('ledger_' + lane, f"""
            SELECT '{lane}', request_id, generation, operation, assignment, claimant, charges[1]
            FROM {DB}.slot_grants s FULL JOIN {DB}.recoverable_grants USING (request_id,generation,operation)
            WHERE held IS DISTINCT FROM false ORDER BY request_id, generation, operation"""))
    tokens = 'array_to_json(stage_tokens)' if revision == diagnose.STAGED else "'[]'"
    shared = rows('managed', f"""
        SELECT jobset, request_id, generation, operation, assignment, claimant, demand, swapping_from, {tokens}
        FROM {DB}.group_evaluation_grants LEFT JOIN {DB}.group_evaluation_lanes USING (ledger_history)
        WHERE held ORDER BY jobset, request_id, generation, operation""")
    group, staged = [], []
    for row in shared:
        key, units, swapping, callers = row.rsplit('|', 3)
        assert json.loads(units) == [{'name': 'cpu', 'units': 1}], row
        group.append(key + '|1')
        if swapping:
            staged.append((key, swapping, sorted(json.loads(callers))))
        else:
            assert not json.loads(callers), row
    return local, group, staged


def compare(revision, mode, summary, state):
    local, group, staged = state
    unchanged = [f'b|{n}|0|0|0|3|1' for n in (1002, 1003, 1004)]
    successor = 'b|1001|0|1|1|3'
    four = [successor + '|1', *unchanged]
    other = ['a|1|0|0|0|3|1']
    if revision == diagnose.STAGED and mode != 'before':
        # Both reads now share a snapshot. The local transfer commits after
        # that snapshot, so the pair still charges max(1,1) until repair.
        assert summary == f'H15 {mode} released=0 local=4 used=4 free=0 admitted=false', summary
        callers = ['caller-1', 'caller-2'] if mode == 'staged' else ['caller-2']
        assert staged == [(successor, '0', callers)]
        assert local == four and group == ['b|1001|0|0|0|3|1', *four]
        return False
    assert not staged
    if local == group == four:
        assert summary == f'H15 {mode} released=1 local=4 used=4 free=0 admitted=false', summary
        return False
    assert mode == 'between' and summary == 'H15 between released=1 local=4 used=3 free=1 admitted=true', summary
    assert local == other + four and group == other + unchanged
    return True


def exercise(repo, tools, revision, mode):
    with diagnose.cluster() as (work, psql):
        services, script = work / 'services', work / 'probe.lean'
        script.write_text(driver(repo, revision))
        with services.open('w') as file:
            for db in ('managed', 'source_a', 'ledger_a', 'source_b', 'ledger_b'):
                subprocess.run(['createdb', db], check=True, timeout=20)
                for name in [db] + {'ledger_b': ['other_b'], 'managed': ['other_managed']}.get(db, []):
                    file.write(f'[{name}]\nhost={work}\nport=5432\ndbname={db}\nuser=lab\n')
        cmd = [tools / 'hydra-lean', '-DwarningAsError=true', '--run', script, psql, services]

        def run(schedule):
            result = subprocess.run([*cmd, schedule], cwd=work, check=False, text=True,
                                    stdout=subprocess.PIPE, timeout=90)
            if result.returncode:
                print(result.stdout, file=sys.stderr, flush=True)
                result.check_returncode()
            return result.stdout.strip()

        summary = run(mode)
        print(summary, flush=True)
        state = snapshot(psql, revision)
        print('before restart', state, flush=True)
        blocker = compare(revision, mode, summary, state)
        for step in ('repair', 'replay'):
            reply = run('restart')
            assert not reply, reply
            observed = snapshot(psql, revision)
            print('after', step, observed, flush=True)
            assert observed == (state[0], state[0], []), step
        if not blocker:
            print(f'H15 control {mode}: four exact holds; fifth denied; restart stable', flush=True)
            return False
        print('H15 BLOCKER between: B/1001 successor uncovered; fifth granted at limit four; '
              'restart restored coverage but left five local and five group holds', flush=True)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path, help='trusted local Git checkout of upstream Hydra')
    parser.add_argument('--revision', choices=REVISIONS, default=diagnose.ACTIVATION)
    args = parser.parse_args()
    repo, revision = args.repo.resolve(), REVISIONS[args.revision]
    if not __debug__:
        parser.error('Do not disable assertions')
    try:
        tools = diagnose.library(repo, revision)
        print(f'H15 candidate {revision}, tools {tools}', flush=True)
        blockers = sum(exercise(repo, tools, revision, mode) for mode in ('before', 'staged', 'between'))
        print(f'H15 takeover comparison: {blockers} blockers', flush=True)
        return int(bool(blockers))
    except (AssertionError, OSError, RuntimeError, ValueError, IndexError, subprocess.SubprocessError):
        traceback.print_exc()
        return 2


if __name__ == '__main__':
    sys.exit(main())
