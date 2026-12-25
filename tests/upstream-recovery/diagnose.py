"""Re-run the H12/H13/H14 review on an exact, locally cached Hydra candidate.

Read fixture setup from the commit, never change a checkout or target an
existing database. Report observations separately from the safety controls.
"""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import os
import shutil
import subprocess
import runpy


BASELINE = '04b6476b61eb1333cbe70ded64b82ca7bba88f5d'
CANDIDATE = '6ba895d11954886390c43de3124fd38a3cda3b38'
GROUP_BUDGET = 'b01985aeeb1ff326180a1b4903f48b1940a42fae'
REVISIONS = {rev[:9]: rev for rev in (BASELINE, CANDIDATE, GROUP_BUDGET)}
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
        if revision != BASELINE:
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
    subprocess.run([tools / 'hydra-lean', '-DwarningAsError=true', '--run', fixture, work,
                    tools / 'hydra-lean-evaluator', psql, bash, Path(chmod).parent], cwd=work,
                   env=os.environ | {'PGDATABASE': 'unavailable'}, check=True, timeout=180)
    print('Detached drain: replacement replayed without relaunch; seal confirmed against original owner', flush=True)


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
    fixture.write_text(program(repo, case, revision))
    setup = tools / 'hydra-managed-warm-setup-postgres'
    args = {'h12': ['postgres'], 'h13': [setup], 'h14': []}[case]
    subprocess.run([tools / 'hydra-lean', '-DwarningAsError=true', '--run', fixture, *args, psql,
                    services, work / 'work'], cwd=work, check=True, timeout=180)
    if case == 'h13':
        pinned = revision == GROUP_BUDGET
        runpy.run_path(str(HERE / 'redirect.py'))['check'](work, setup, psql, dbs, pinned=pinned)
        if revision != BASELINE:
            runpy.run_path(str(HERE / 'partial.py'))['check'](work, setup, psql, pinned=pinned)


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
    parser.add_argument('--revision', choices=REVISIONS, default=BASELINE[:9])
    args = parser.parse_args()
    revision = REVISIONS[args.revision]
    if not __debug__:
        parser.error('Do not disable assertions')
    repo = args.repo.resolve()
    tools = library(repo, revision)
    print(f'Candidate {revision}, tools {tools}', flush=True)
    with cluster() as (work, psql):
        for case in (['h12', 'h13', 'h14'] if args.case == 'all' else [args.case]):
            run(repo, work / case, case, tools, psql, revision)
            if case == 'h12' and revision != BASELINE:
                detached(repo, work / 'detached', tools, psql, revision)
            if case == 'h14' and revision != BASELINE:
                runpy.run_path(str(HERE / 'cutover.py'))['check'](
                    work / case, psql, (tools, program(repo, case, revision)),
                    (library(repo, BASELINE), program(repo, case, BASELINE)),
                    expect_migration=revision == GROUP_BUDGET)


if __name__ == '__main__':
    main()
