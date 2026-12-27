"""Check documented argument lists with the actual, side-effect-free parsers."""
import contextlib
import io
import re
import runpy
import shlex
import subprocess
from functools import cache
from pathlib import Path

from cases import PROBES
from evidence import INVENTORY_GUESTS, PRIVATE_GUESTS
from matrix import host_targets, read_scenarios

EC2 = runpy.run_path('modules/ec2/cli.py')
GUESTS = INVENTORY_GUESTS | PRIVATE_GUESTS
OPT_INS = host_targets(read_scenarios())['optIn']


def check_targets(text, targets):
    allowed = set(targets['apps'] + targets['packages'])
    for kind, names in targets.items():
        allowed.update(f'{kind}.x86_64-linux.{name}' for name in names)
    for label in re.findall(r'\.#([\w.*{},-]*)', text):
        label = label.rstrip('.,')
        if label == 'deploy-*' and any(a.startswith('deploy-') for a in targets['apps']):
            continue  # README shorthand for the deployers, not a literal target
        before, brace, rest = label.partition('{')
        group, end, after = rest.partition('}')
        names = [before + item + after for item in group.split(',')] if brace and end else [label]
        for name in names:
            if not name or name not in allowed:
                raise ValueError(f'unknown target: .#{name}')


@cache
def eks(*args):
    # Source trusted code only. The guide supplies argv, never shell source.
    script = '''set -eu
source scripts/deploy-eks-fleet.sh
parse_eks "$@"
printf '%s\\n' "$CMD" "$STATE_DIR" "${!EKS_REQUIRED[@]}"'''
    result = subprocess.run(['bash', '--noprofile', '--norc', '-c', script, 'docs', *args],
                            text=True, capture_output=True, timeout=10)
    if result.returncode:
        raise ValueError(f'invalid deploy-eks-fleet arguments: {args}')
    command, state, *commands = result.stdout.splitlines()
    return command, state, set(commands)


@cache
def ec2(*args):
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            EC2['parse_deploy'](list(args))
    except SystemExit as error:
        raise ValueError(f'invalid deploy-ec2 arguments: {args}') from error


def invocation(app, args):
    if app == 'test-terraform' and not args:
        return
    if not args or args[0] != '--':
        raise ValueError(f'missing -- for {app}')
    args = args[1:]
    if app == 'deploy-ec2' and args:
        # Exercise the guide's function and static template with real actions.
        if args[1:] == ['fleet', '$file', '$state', '$@']:
            args[-1] = 'verify'
        if args[1:] == ['static', 'DEPLOYMENT.json', 'STATE', 'ACTION']:
            args[-1] = 'verify'
        for profile in (['managed-ec2', 'nixos-ha'] if args[0] == '$profile' else args[:1]):
            ec2(profile, *args[1:])
    elif app == 'deploy-eks-fleet':
        # shlex leaves the documented digest substitutions as literal text.
        images = {f'$repo@$(cat $fleet/{role}.digest)': 'example.invalid/test@sha256:' + 'a' * 64
                  for role in ('control', 'worker')}
        eks(*(images.get(arg, arg) for arg in args))
    elif app == 'check-ec2-termination':
        if len(args) != 1 or not args[0] or args[0].startswith('-'):
            raise ValueError('expected one termination binding')
    else:
        raise ValueError(f'invalid {app} arguments: {args}')


def builds(targets):
    return (set(targets['checks'] + targets['packages']) | OPT_INS) - GUESTS.keys()


def acceptance(args, targets):
    if args in (['cli'], ['inventory']) or (len(args) == 3 and args[:2] == ['plans', '--mirror']
                                           and args[2].startswith('/')):
        return
    choices = {'builds': builds(targets), 'guests': GUESTS, 'probes': PROBES}
    if (not args or args[0] not in choices or len(set(args[1:])) != len(args[1:])
            or any(name not in choices[args[0]] for name in args[1:])):
        raise ValueError(f'invalid acceptance selection: {args}')


def check_commands(code, targets, *, inline=False):
    for line in code.replace('\\\n', ' ').splitlines():
        if line.lstrip().startswith('#'):
            continue
        if 'nix build ' in line:
            for target in re.findall(r'\.#([\w-]+)(?:\s|$|\))', line):
                if target not in targets['packages']:
                    raise ValueError(f'unknown package: {target}')
        for app, arguments in re.findall(r'\bnix run\s+[^;&|]*?\.#([\w-]+)([^;&|]*)', line):
            if app not in targets['apps']:
                raise ValueError(f'unknown app: {app}')
            invocation(app, shlex.split(arguments, comments=True))
        for cmd, tail in re.findall(r'(?:^|[;(&|]|\bthen)\s*(fleet|accept|history_tool|deploy-eks-fleet|register-initial|admission)\s+([^;&|)]+)', line):
            args = shlex.split(tail, comments=True)
            if cmd == 'fleet':
                # Only strip the actual redirection; trailing flags are still arguments.
                if args[:2] == ['admissions', '>$proofs']:
                    del args[1]
                guard = re.match(r'if \[ "\$profile" = ([\w-]+) \]; then fleet ', line.strip())
                profiles = ('managed-ec2', 'nixos-ha')
                if guard:
                    profiles = (guard[1],)
                elif inline and args and args[0] in EC2['CAPACITY']:
                    profiles = ('managed-ec2',)
                for profile in profiles:
                    ec2(profile, 'fleet', 'file', 'state', *args)
            elif cmd in ('register-initial', 'admission'):
                if '--invocation' in args:
                    i = args.index('--invocation') + 1
                    if args[i:i + 1] == ['ID']:
                        args[i] = 'a' * 32
                ec2('nixos-ha', 'static', 'file', 'state', cmd, *args)
            elif cmd == 'accept':
                acceptance(args, targets)
            elif cmd == 'deploy-eks-fleet':
                eks('--context', 'example', *args)
            else:
                raise ValueError('retired history_tool command')
        for path in re.findall(r'\bpython3\s+(?:-[IB]+\s+)*((?:tests|modules|examples)/[\w./-]+)', line):
            if '..' in Path(path).parts or not Path(path).is_file():
                raise ValueError(f'unknown Python program: {path}')


def check_interfaces(pages, targets):
    runs = set(re.findall(r'\bnix run [^\n`]*?\.#([\w-]+)', '\n'.join(pages.values())))
    if missing := set(targets['apps']) - runs:
        raise ValueError(f'no documented invocation: {sorted(missing)}')
    guide = pages['docs/testing.md']
    checks = guide.partition('| Cases | Required distinction |')[2].split('\n\n')[0]
    labels = {item for cell in re.findall(r'^\| (`[^|]+) \|', checks, re.M)
              for item in re.findall(r'`([^`]+)`', cell)}
    if not labels or not labels <= builds(targets):
        raise ValueError(f'unknown build in testing guide: {labels - builds(targets)}')
    # Every published guest plus the two private roster drills has a row.
    seen = set()
    for table in guide.split('| Selection | GiB |')[1:]:
        for row in table.split('\n\n')[0].splitlines()[2:]:
            fields = row.split('|')
            if len(fields) < 5 or not re.fullmatch(r'`[^`]+`(?:[, /]+`[^`]+`)*', fields[1].strip()):
                raise ValueError(f'invalid guest memory row: {row}')
            items = [i.removeprefix('accept guests ') for i in re.findall(r'`([^`]+)`', fields[1])]
            detail = fields[2].strip()
            if not re.fullmatch(r'\d+(?: / \d+)*', detail):
                raise ValueError(f'wrong memory: {row}')
            limits = [int(value) for value in detail.split(' / ')]
            if len(limits) == 1:
                limits *= len(items)
            if limits != [GUESTS.get(name) for name in items] or seen.intersection(items):
                raise ValueError(f'unknown guest or wrong memory: {row}')
            seen.update(items)
    if seen != set(INVENTORY_GUESTS) | {'ha-roster', 'eks-roster'}:
        raise ValueError('incomplete guest memory tables')
    ec2_guide = pages['docs/ec2.md']
    if 'fleet() { nix run .#deploy-ec2 -- "$profile" fleet "$file" "$state" "$@"; }' not in ec2_guide:
        raise ValueError('invalid fleet wrapper')
    table = ec2_guide.partition('| Boundary | Safe next action |\n')[2].split('\n\n')[0]
    expected = {'credentials', 'install', 'bootstrap', 'grants', 'prepare', 'resume-prepare',
                'configure', 'finalize', 'first-start', 'activate'}
    actions = [a for row in table.splitlines()[1:] for a in re.findall(r'`([^`]+)`', row.split('|')[1])]
    if sorted(actions) != sorted(expected) or not expected <= set(EC2['FLEET']):
        raise ValueError('missing or invalid EC2 retry table')
    table = pages['examples/eks-fleet/README.md'].partition('| Latest winning assignment, pending request | Action |\n')[2].split('\n\n')[0]
    replans = set(re.findall(r'^\| [^|]+ \| `([^`]+)`', table, re.M))
    commands = eks('--context', 'example', 'status')[2]
    if replans != {cmd for cmd in commands if cmd.startswith('replan-')}:
        raise ValueError('EKS recovery table disagrees with deploy-eks-fleet')
    # The shell dispatch and the option declarations are separate lists.
    for name, expected in [('eks-fleet', commands), ('ec2', {'inventory', 'fleet', 'static'})]:
        script = Path(f'scripts/deploy-{name}.sh').read_text()
        actual = {cmd for group in re.findall(r'^  ([a-z][\w|-]*)\)', script, re.M) for cmd in group.split('|')}
        if actual != expected:
            raise ValueError(f'{name} dispatch disagrees with CLI: {actual ^ expected}')
