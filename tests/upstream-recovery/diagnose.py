"""Re-run the H12/H13/H14 review on an exact, locally cached Hydra candidate.

Read fixture setup from the commit, never change a checkout or target an
existing database. By default reproduce the historical observations, including
known blockers. Use --strict to require recovery, not just reproduction.
"""
import argparse
import os
import runpy
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

BASELINE = '04b6476b61eb1333cbe70ded64b82ca7bba88f5d'
CANDIDATE = '6ba895d11954886390c43de3124fd38a3cda3b38'
GROUP_BUDGET = 'b01985aeeb1ff326180a1b4903f48b1940a42fae'
REVIEW = 'd51f7ce16c86fa9eaac082c60b400a27babf4ace'
OID_PIN = '7a7eb96996a29741a6253fbf36b982a14815c2cf'
ACTIVATION = '2d7e82797b49324a626f13d0dbf04c6288ab1939'
STAGED = 'ca20fdf8ddb049569f4079b87b1ca5461ae75486'


@dataclass(frozen=True)
class Fixtures:
    pages_and_drain: bool = False
    partial: bool = False
    pinned: bool = False
    cutover: bool = False
    migration: bool = False
    oid_pins: bool = False


# Select fixtures by the full, reviewed Git object, never by revision ordering
# or the checkout's HEAD. The nine-character names are exact CLI aliases only.
EARLY = Fixtures(pages_and_drain=True, partial=True, cutover=True)
EXTENDED = replace(EARLY, pinned=True, migration=True)
PINNED_DATABASES = replace(EXTENDED, oid_pins=True)
FIXTURES = {BASELINE: Fixtures(), CANDIDATE: EARLY, GROUP_BUDGET: EXTENDED, REVIEW: EXTENDED,
            OID_PIN: PINNED_DATABASES, ACTIVATION: PINNED_DATABASES, STAGED: PINNED_DATABASES}
REVISIONS = {key: rev for rev in FIXTURES for key in (rev[:9], rev)}
HERE = Path(__file__).resolve().parent


def output(*args):
    return subprocess.check_output(args, text=True, timeout=90)


def library(repo, revision):
    attr = f'git+{repo.as_uri()}?rev={revision}#packages.x86_64-linux.hydra-lean-runtime.productionLibrary.drvPath'
    drv = output('nix', 'eval', '--offline', '--builders', '', '--max-jobs', '1', '--cores', '1',
                 '--no-write-lock-file', '--raw', attr)
    path = output('nix-store', '-q', '--outputs', drv).strip()
    if output('nix-store', '-q', '--deriver', path).strip() != drv:
        raise RuntimeError('Unverified Hydra production library')
    return Path(path) / 'bin'


def program(repo, case, revision):
    def source(name):
        return output('git', '-C', repo, 'show', f'{revision}:lean-tests/{name}.lean')

    if case == 'h13':
        return source('control/SetupReceiptRecovery')
    if case == 'h12':
        src = source('gateways/EvaluatorOutageProgress')
        probe = (HERE / 'interrupt.lean.inc').read_text()
        if FIXTURES[revision].pages_and_drain:
            src = 'import HydraEvaluationPostgres.Journal\nimport HydraEvaluationNixCache.Profiles\n' + src
            extra = ''.join((HERE / f'{name}.lean.inc').read_text() for name in ('pages', 'pending'))
            probe = probe.replace('  Hydra.Sql.Postgres.closePool', extra + '  Hydra.Sql.Postgres.closePool')
        return src[:src.index('  -- 1. FRESH')] + probe + '\n' + src[src.index('public def main :'):]
    src = source('control/HostGroupElection')
    return (src[:src.index('/-!')] + src[src.index('open Lean (Json toJson)'):src.index('private def serveBlackhole')]
            + src[src.index('private def mkRouteServer'):src.index('      -- Phase 1:')]
            + '''      serve (mkRouteServer fleet 20 actor20) fun port20 => do
        let cfgRoutine := mkCfg port20 false true true
        let proof := "host-terminated:ec2:i-0022:claimant-22:proof-22"
''' + src[src.index('        let pool22 ←'):src.index('        let rec22 ←')]
            + (HERE / 'replay.lean.inc').read_text())


def lean(args, *, evidence, **kwargs):
    # The Lean probes report unsafe observations even on a successful exit.
    result = subprocess.run(args, check=False, capture_output=True, text=True, timeout=180, **kwargs)
    print(result.stdout, end='', flush=True)
    print(result.stderr, end='', file=sys.stderr, flush=True)
    result.check_returncode()
    # Silence (e.g. a missing fixture splice) is not evidence of recovery.
    for marker in evidence:
        assert marker in result.stdout, f'missing fixture evidence: {marker}'
    count = (result.stdout + result.stderr).count('BLOCKER')
    if not count and 'Case 1 state:held:children' in evidence:
        # Do not certify an uncharged parent left childless, even if a
        # fixture stopped printing its diagnostic label.
        for n in (1, 2, 3):
            assert (f'Case {n} state:held:children first=true succeeded:false:1 '
                    'nextTrue=11/11 final=succeeded:false:1') in result.stdout.splitlines()
        if 'Multi-page 5:' in evidence:
            for n in (4, 5):
                assert (f'Multi-page {n}: cursor=129/129, first=succeeded:false:1, '
                        'after twelve=succeeded:false:1') in result.stdout.splitlines()
    return count


def detached(repo, work, tools, psql, revision):
    # Keep the fixture's acknowledgement loss, listener replacement, owner
    # join, epoch change and blocked publication. Only add a drain before
    # removing the first listener. No laws package is needed at runtime.
    name = 'lean-tests/compute/ManagedPostgresEvaluator.lean'
    source = output('git', '-C', repo, 'show', f'{revision}:{name}')
    law = 'import HydraEvaluationNixCacheLaws.ManagedIets.JoinReceipt\n'
    anchor = '      redeliver root worker\n'
    assert source.count(law) == source.count(anchor) == 1
    work.mkdir(mode=0o700)
    fixture = work / 'detached.lean'
    fixture.write_text(source.replace(law, '').replace(anchor, anchor + (HERE / 'detached.lean.inc').read_text()))
    bash, chmod = shutil.which('bash'), shutil.which('chmod')
    if not bash or not chmod or not all(os.access(Path(chmod).with_name(x), os.X_OK) for x in ('cp', 'sleep')):
        raise RuntimeError('Requires Bash and a common coreutils bin directory for chmod, cp and sleep')
    subprocess.run(['createdb', 'managed_capture'], check=True, timeout=20)
    (work / 'service.conf').write_text(f'[capture]\nhost={work.parent}\nport=5432\nuser=lab\ndbname=managed_capture\n')
    blockers = lean([tools / 'hydra-lean', '-DwarningAsError=true', '--run', fixture, work,
                     tools / 'hydra-lean-evaluator', psql, bash, Path(chmod).parent], cwd=work,
                    env=os.environ | {'PGDATABASE': 'unavailable'}, evidence=['Detached drain: listener removable'])
    print('Detached drain: replacement replayed without relaunch; seal confirmed against original owner', flush=True)
    return blockers


def run(repo, work, case, tools, psql, revision):
    dbs = {'h12': ['outage_managed', 'outage_eval_a', 'outage_eval_b', 'outage_journal'],
           'h13': ['sr_src_a', 'sr_led_a', 'sr_src_b', 'sr_led_b', 'sr_man', 'sr_part_src', 'sr_part_led', 'sr_part_man'],
           'h14': ['hg_managed']}[case]
    work.mkdir(mode=0o700)
    os.environ['PGHOST'] = str(work.parent)
    services = work / 'services'
    with services.open('w') as settings:
        for db in dbs:
            subprocess.run(['createdb', db], check=True, timeout=20)
            settings.write(f'[{db}]\nhost={work.parent}\nport=5432\ndbname={db}\nuser=lab\n')
    fixture = work / f'{case}.lean'
    source = program(repo, case, revision)
    fixture.write_text(source)
    setup = tools / 'hydra-managed-warm-setup-postgres'
    args = {'h12': ['postgres'], 'h13': [setup], 'h14': []}[case]
    fixtures = FIXTURES[revision]
    evidence = {'h12': [f'Case {n} state:held:children' for n in (1, 2, 3)],
                'h13': ['SetupReceiptRecovery:'],
                'h14': ['Control: incident 1 retired=2', 'Idle replay:', 'Later grant:']}[case]
    if case == 'h12' and fixtures.pages_and_drain:
        evidence.extend(['Multi-page 4:', 'Multi-page 5:', 'Listener fence:'])
    blockers = lean([tools / 'hydra-lean', '-DwarningAsError=true', '--run', fixture, *args, psql,
                     services, work / 'work'], cwd=work, evidence=evidence)
    if case == 'h12' and fixtures.pages_and_drain:
        blockers += detached(repo, work.parent / 'detached', tools, psql, revision)
    if case == 'h13':
        identity = {'pinned': fixtures.pinned, 'oid_pins': fixtures.oid_pins}
        runpy.run_path(str(HERE / 'redirect.py'))['check'](work, setup, psql, dbs, **identity)
        if fixtures.partial:
            blockers += runpy.run_path(str(HERE / 'partial.py'))['check'](work, setup, psql, **identity)
    if case == 'h14' and fixtures.cutover:
        blockers += runpy.run_path(str(HERE / 'cutover.py'))['check'](
            work, psql, (tools, source), (library(repo, BASELINE), program(repo, case, BASELINE)),
            expect_migration=fixtures.migration)
    return blockers


@contextmanager
def cluster():
    os.umask(0o077)
    for name in list(os.environ):
        if name.startswith('PG'):
            del os.environ[name]
    psql = shutil.which('psql')
    if not psql or ' 18.' not in output(psql, '--version'):
        raise RuntimeError('Requires PostgreSQL 18 on PATH')
    os.environ['PATH'] = str(Path(psql).parent) + os.pathsep + os.environ['PATH']
    with TemporaryDirectory(prefix='hydra-review-', dir='/tmp') as scratch:
        work = Path(scratch)
        os.environ.update(PGDATA=str(work / 'data'), PGHOST=scratch, PGPORT='5432', PGUSER='lab',
                          LEAN_NUM_THREADS='1', TMPDIR=scratch)
        subprocess.run(['initdb', '--no-locale', '--encoding=UTF8', '--username=lab', '--auth-host=reject',
                        '--auth-local=trust', '-c', 'shared_buffers=16MB', '-c', 'max_connections=50'],
                       check=True, stdout=subprocess.DEVNULL, timeout=45)
        subprocess.run(['pg_ctl', '-w', '-l', work / 'server.log', '-o',
                        f"-k {work} -c listen_addresses= -c max_parallel_workers=0 -c work_mem=1MB", 'start'],
                       check=True, timeout=60)
        try:
            yield work, psql
        finally:
            subprocess.run(['pg_ctl', '-w', '-m', 'immediate', 'stop'], check=True, timeout=60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path, help='local Hydra Git checkout containing the candidate')
    parser.add_argument('case', choices=['h12', 'h13', 'h14', 'all'])
    parser.add_argument('--revision', choices=REVISIONS, default=BASELINE[:9], metavar='SHA',
                        help='full SHA or exact alias: ' + ', '.join(rev[:9] for rev in FIXTURES))
    parser.add_argument('--strict', action='store_true',
                        help='fail after all selected cases on any blocker or missing acceptance fixture')
    args = parser.parse_args()
    revision = REVISIONS[args.revision]
    if not __debug__:
        parser.error('Do not disable assertions')
    if FIXTURES[revision].oid_pins and not args.strict:
        parser.error('Use --strict for candidates with pinned OIDs; no historical expectation assigned')
    repo = args.repo.resolve()
    tools = library(repo, revision)
    print(f'Candidate {revision}, tools {tools}', flush=True)
    cases = ['h12', 'h13', 'h14'] if args.case == 'all' else [args.case]
    with cluster() as (work, psql):
        observed = {case: run(repo, work / case, case, tools, psql, revision) for case in cases}
    mode = 'Strict acceptance' if args.strict else 'Historical reproduction'
    print(f'{mode}, observed blockers: {observed}', flush=True)
    if args.strict:
        fixtures = FIXTURES[revision]
        complete = {'h12': fixtures.pages_and_drain, 'h13': fixtures.partial and fixtures.pinned,
                    'h14': fixtures.cutover and fixtures.migration}
        missing = [case for case in cases if not complete[case]]
        if missing:
            print('Incomplete acceptance fixtures:', ', '.join(missing), file=sys.stderr)
        if missing or any(observed.values()):
            raise SystemExit(1)
    else:
        # Keep the historical negative controls reproducible. Never use these
        # counts to decide strict acceptance, even on a known-broken revision.
        expected = {BASELINE: {'h12': 2, 'h14': 2}, CANDIDATE: {'h12': 1, 'h13': 8, 'h14': 3},
                    GROUP_BUDGET: {'h13': 4}, REVIEW: {'h13': 4}}[revision]
        assert observed == {case: expected.get(case, 0) for case in cases}, 'historical observations changed'


if __name__ == '__main__':
    main()
