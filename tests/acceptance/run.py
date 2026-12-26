"""Run one offline acceptance phase from a clean checkout; stop at the first non-pass."""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROBES_DIR = HERE.parent / 'upstream-recovery'
sys.path[:0] = [str(HERE), str(HERE.parent / 'baseline'), str(PROBES_DIR)]
import compare
import diagnose
import matrix
from cases import PROBES, check_admission, check_probe, check_strict
from evidence import PRIVATE_GUESTS, PUBLIC_GUESTS, guest_seconds
from local import Deferred, build, capacity, evaluate, output, revision, scheduled, step

del sys.path[:3]

CANDIDATES = {key: rev for rev in (diagnose.ACTIVATION, diagnose.STAGED) for key in (rev, rev[:9])}
GUESTS = PUBLIC_GUESTS | PRIVATE_GUESTS


def select(available, names):
    if len(names) != len(set(names)) or not set(names) <= set(available):
        raise ValueError(f'unknown or repeated selection {names}; choose from {list(available)}')
    return names or list(available)


def fixture(repo, upstream, name):
    capacity(GUESTS.get(name, 0))
    return evaluate('--file', str(HERE / 'fixture.nix'), PROBE_NAME=name,
                    PROBE_OPTIONS=json.dumps(PROBES.get(name)), HYDRA_REV=upstream,
                    HYDRA_REF=f'git+{repo.as_uri()}?rev={upstream}')


def packaged(directory, name, target):
    result = build(directory, target, GUESTS.get(name, 0), log=name in GUESTS or name in PROBES)
    if name in GUESTS:
        result['guest_seconds'] = guest_seconds(name, (directory / 'test.log').read_text(errors='replace'))
    elif name in PROBES:
        check_probe(name, (directory / 'test.log').read_text())
    return result


def standalone(directory, name, repo, upstream, tools):
    args = [sys.executable, '-IB', PROBES_DIR / (('diagnose' if name == 'strict' else name) + '.py'), repo]
    if name == 'strict':
        args.extend(['all', '--strict'])
    if name != 'replan':
        args.extend(['--revision', upstream])
    log = directory / 'test.log'
    with log.open('w') as stream:
        subprocess.run(args, stdout=stream, stderr=subprocess.STDOUT, check=True)
    text = log.read_text()
    if name == 'strict':
        check_strict(upstream, str(tools), text)
    else:
        check_admission(name, upstream, tools, text)
    return {'status': 'executed'}


def cli_contract(directory, programs):
    with tempfile.TemporaryDirectory() as tmp, (directory / 'cli.log').open('w') as stream:
        subprocess.run(['bash', HERE.parent / 'contracts/cli.sh', programs['deploy-ec2'], programs['deploy-eks-fleet']],
                       cwd=tmp, stdout=stream, stderr=subprocess.STDOUT, check=True)
    return {'status': 'executed'}


def run(args):
    head = revision()
    compare.check_plan()
    os.environ['EXAMPLES_REF'] = f'git+{Path.cwd().as_uri()}?rev={head}'
    upstream = CANDIDATES[args.candidate]
    root = args.state / head
    group = args.phase
    identity = {'examples': head, 'phase': group}
    destination = root / group
    inventory = {}
    if group in ('inventory', 'public', 'guests'):
        step(root / 'inventory', {'examples': head, 'phase': 'inventory'}, matrix.capture)
        if group == 'inventory':
            return
        current = json.loads((root / 'inventory/current.json').read_text())
        inventory = current['checks'] | current['packages']
    if group in ('candidate', 'admission'):
        destination /= upstream
        identity['hydra'] = upstream
        if output('git', '-C', args.hydra, 'rev-parse', upstream + '^{commit}') != upstream:
            raise ValueError('missing exact published Hydra object')
    names = {
        'candidate': ['strict', *PROBES],
        'admission': ['takeover', 'activation_setup', 'fenced'] + (['replan'] if upstream == diagnose.STAGED else []),
        'cli': sorted(matrix.APPS - {'test-terraform'}), 'plans': ['test-terraform'],
        'guests': list(GUESTS), 'public': sorted(inventory.keys() - PUBLIC_GUESTS.keys()),
    }[group]
    programs = {}
    selected = select(names, args.names)
    if group == 'admission' and {'fenced', 'replan'}.intersection(selected) and not importlib.util.find_spec('psycopg2'):
        raise ValueError('select a Python interpreter with psycopg2 for fenced and replan')
    for name in selected:
        job = dict(identity, name=name)
        if name == 'surge':
            job['hydra'] = diagnose.GROUP_BUDGET
        if group in ('cli', 'plans'):
            capacity()
            program, target = matrix.app_target(name)
            programs[name] = program
            job.update(program=program, target=target)
            if group == 'plans':
                job.update(mirror=str(args.mirror), providers=matrix.providers(args.mirror))
            action = partial(matrix.application, program=program, target=target,
                             mirror=args.mirror, providers=job.get('providers'))
        elif name == 'strict' or group == 'admission':
            capacity()
            tools = diagnose.library(args.hydra, upstream)
            job['library'] = {'out': str(tools.parent), 'drv': output('nix-store', '-q', '--deriver', tools.parent)}
            action = partial(standalone, name=name, repo=args.hydra, upstream=upstream, tools=tools)
        else:
            target = inventory.get(name) or fixture(args.hydra, job.get('hydra', ''), name)
            job['target'] = target
            action = partial(packaged, name=name, target=target)
        step(destination / name, job, action, GUESTS.get(name, 0))
    if group == 'cli':
        step(destination / 'dispatch', dict(identity, programs=programs), partial(cli_contract, programs=programs))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['inventory', 'public', 'cli', 'plans', 'guests', 'candidate', 'admission'])
    parser.add_argument('names', nargs='*', help='optional exact case names; omit for the entire phase')
    parser.add_argument('--state', type=Path, required=True, help='private evidence directory outside the checkout')
    parser.add_argument('--hydra', type=Path, default=Path('../hydra'), help='trusted local Hydra clone')
    parser.add_argument('--candidate', choices=CANDIDATES, default=diagnose.STAGED[:9])
    parser.add_argument('--mirror', type=Path, help='approved offline provider mirror for plans')
    parser.add_argument('--lock', type=Path, help='shared schedule lock; defaults to the Git common directory')
    args = parser.parse_intermixed_args()
    if Path.cwd() != HERE.parents[1] or not __debug__:
        parser.error('run at the repository root with assertions enabled')
    if args.names and args.phase in ('inventory', 'cli', 'plans'):
        parser.error('this phase does not take individual case names')
    args.state = args.state.resolve()
    args.hydra = args.hydra.resolve()
    if args.state.is_relative_to(Path.cwd()) or args.state.is_relative_to(args.hydra):
        parser.error('use a private state directory outside both repositories')
    if args.phase == 'plans' and (not args.mirror or not args.mirror.is_dir()):
        parser.error('plans requires --mirror DIRECTORY')
    if args.mirror:
        args.mirror = args.mirror.resolve()
    os.umask(0o077)
    os.nice(19)
    args.state.mkdir(parents=True, exist_ok=True)
    info = args.state.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        parser.error('use your own private state directory (mode 0700)')
    for key in list(os.environ):
        if key.startswith(('AWS_', 'TF_', 'TOFU_')):
            del os.environ[key]
    os.environ.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                      AWS_EC2_METADATA_DISABLED='true', RAYON_NUM_THREADS='1', GOMAXPROCS='1',
                      NIX_CONFIG='experimental-features = nix-command flakes\nbuilders =\nsubstituters =\nmax-jobs = 1\ncores = 1\nconnect-timeout = 1')
    with scheduled(args.lock or Path(output('git', 'rev-parse', '--git-common-dir')) / 'hydra-acceptance.lock'):
        run(args)


if __name__ == '__main__':
    try:
        main()
    except Deferred as error:
        print('Defer for capacity:', error, file=sys.stderr)
        sys.exit(75)
    except subprocess.CalledProcessError as error:
        print(error, file=sys.stderr)
        sys.exit(error.returncode if error.returncode in (1, 2) else 2)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        sys.exit(2)
