"""Run one offline acceptance phase from a clean checkout; stop at the first non-pass."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / 'baseline')]
import compare
import matrix
from cases import PROBES
from evidence import INVENTORY_GUESTS, PRIVATE_GUESTS
from local import BUILD_FILES, Deferred, build, capacity, evaluate, output, revision, scheduled, step

del sys.path[:2]

GUESTS = INVENTORY_GUESTS | PRIVATE_GUESTS


def select(available, names):
    if len(names) != len(set(names)) or not set(names) <= set(available):
        raise ValueError(f'unknown or repeated selection {names}; choose from {list(available)}')
    return names or list(available)


def workloads(inventory):
    return {'guests': GUESTS, 'probes': PROBES, 'builds': sorted(inventory.keys() - INVENTORY_GUESTS.keys())}


def fixture(name, pin, known):
    capacity(GUESTS.get(name, 0))
    target = evaluate('--file', str(HERE / 'fixture.nix'), PROBE_NAME=name,
                      PROBE_OPTIONS=json.dumps(PROBES.get(name)), HYDRA_PIN=json.dumps(pin))
    matrix.distinct_targets([*known, target])
    return target


def cli_contract(directory, programs):
    with tempfile.TemporaryDirectory() as tmp, (directory / 'cli.log').open('w') as stream:
        subprocess.run(['bash', HERE.parent / 'contracts/cli.sh', programs['deploy-ec2'], programs['deploy-eks-fleet']],
                       cwd=tmp, stdout=stream, stderr=subprocess.STDOUT, check=True)
    return {'status': 'executed'}


def run(args):
    head = revision()
    compare.check_plan()
    os.environ['EXAMPLES_REF'] = f'git+{Path.cwd().as_uri()}?rev={head}'
    pin = compare.locked_pin()
    root = args.state / head
    group = args.phase
    identity = {'examples': head, 'hydra': pin, 'phase': group}
    destination = root / group
    step(root / 'inventory', dict(identity, phase='inventory'), partial(matrix.capture, pin=pin))
    current = json.loads((root / 'inventory/current.json').read_text())
    inventory = matrix.inventory(current, matrix.read_scenarios(), pin)
    if group == 'inventory':
        return
    if group in ('cli', 'plans'):
        programs = {}
        names = sorted(matrix.APPS - {'test-terraform'}) if group == 'cli' else ['test-terraform']
        for name in names:
            capacity()
            program, target = matrix.app_target(name, current['apps'][matrix.HOST][name])
            programs[name] = program
            job = dict(identity, name=name, program=program, target=target)
            if group == 'plans':
                job.update(mirror=str(args.mirror), providers=matrix.providers(args.mirror))
            step(destination / name, job, partial(matrix.application, job=job))
        if group == 'cli':
            step(destination / 'dispatch', dict(identity, programs=programs), partial(cli_contract, programs=programs))
        return

    for name in select(workloads(inventory)[group], args.names):
        if group == 'probes' or name in PRIVATE_GUESTS:
            inventory[name] = fixture(name, pin, inventory.values())
        gib = GUESTS.get(name, 0)
        job = dict(identity, name=name, target=inventory[name])
        step(destination / name, job, partial(build, target=inventory[name], gib=gib, log=True), gib)


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('phase', choices=['inventory', *BUILD_FILES])
    parser.add_argument('names', nargs='*', help='optional exact case names; omit for the entire phase')
    parser.add_argument('--state', type=Path, required=True, help='private evidence directory outside the checkout')
    parser.add_argument('--mirror', type=Path, help='approved offline provider mirror for plans')
    parser.add_argument('--lock', type=Path, help='shared schedule lock; defaults to the Git common directory')
    args = parser.parse_intermixed_args(argv)
    if args.names and args.phase in ('inventory', 'cli', 'plans'):
        parser.error('this phase does not take individual case names')
    if args.phase == 'plans' and not args.mirror:
        parser.error('plans requires --mirror DIRECTORY')
    return args


def main():
    args = parse()
    if Path.cwd() != HERE.parents[1] or not __debug__:
        raise ValueError('run at the repository root with assertions enabled')
    args.state = args.state.resolve()
    if args.state.is_relative_to(Path.cwd()):
        raise ValueError('use a private state directory outside the checkout')
    if args.phase == 'plans' and not args.mirror.is_dir():
        raise ValueError('plans requires --mirror DIRECTORY')
    if args.mirror:
        args.mirror = args.mirror.resolve()
    os.umask(0o077)
    os.nice(19)
    args.state.mkdir(parents=True, exist_ok=True)
    info = args.state.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('use your own private state directory (mode 0700)')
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
