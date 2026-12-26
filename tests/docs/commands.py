"""Recognize documented local flake targets and operator command forms."""
import ast
import re
import shlex
from pathlib import Path
from textwrap import dedent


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


def subcommands(path):
    # Read argparse definitions without importing the operators. They declare
    # literal subparsers and simple loops over tuples of action names.
    tree = ast.parse(Path(path).read_text())
    actions = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == 'add_parser':
            arg = node.args[0]
            if isinstance(arg, ast.Constant):
                actions.add(arg.value)
            else:
                loop, = (n for n in ast.walk(tree) if isinstance(n, ast.For) and node in ast.walk(n))
                actions.update(ast.literal_eval(loop.iter))
        if node.func.attr == 'add_argument' and ast.literal_eval(node.args[0]) == 'action':
            choices, = (kw.value for kw in node.keywords if kw.arg == 'choices')
            actions.update(ast.literal_eval(choices))
    return actions


def deployers(source):
    # Cross-check the exported help against actual shell dispatch, including
    # the early exits before the EC2 case statement.
    for body in source.split('Usage: nix run .#')[1:]:
        name = body.split()[0]
        usage = re.search(r'Commands:\n(.*?)^ *USAGE$', body, re.M | re.S)[1]
        entries = re.findall(r'^([a-z][\w-]*)(.*(?:\n +.*)*)$', dedent(usage), re.M)
        listed = {cmd: re.split(r' {2,}(?=[a-z])', args, 1)[0].strip() for cmd, args in entries}
        dispatch = body.split('case "$CMD" in')[1]
        actual = set(re.findall(r'^ *if \[\[ "\$CMD" == "([\w-]+)"', body, re.M))
        for group in re.findall(r'^ *([a-z][\w|-]*)\)', dispatch, re.M):
            actual.update(group.split('|'))
        if listed.keys() != actual:
            raise ValueError(f'{name} usage/dispatch disagree: {listed.keys() ^ actual}')
        yield name, listed


APPS = '\n'.join(Path(f'scripts/deploy-{app}.sh').read_text() for app in ('eks-fleet', 'ec2'))
ACTIONS = dict(deployers(APPS))
ACTIONS.update({
    'fleet': subcommands('modules/ec2/distributed.py'),
    'static': subcommands('modules/ec2/static_operator.py'),
    'history_tool': subcommands('modules/history/history.py'),
})


def action(command, word):
    if word not in ACTIONS[command]:
        raise ValueError(f'unknown {command} action: {word}')


def deploy_args(app, command, args):
    # The usage synopses have positional operands first, then flags. Square
    # brackets mark optional arguments; a trailing ellipsis allows repetition.
    action(app, command)
    usage = ACTIONS[app][command]
    operands = usage.partition('--')[0].rstrip(' [')
    count = next((i for i, arg in enumerate(args) if arg.startswith('--')), len(args))
    if count < len(operands.partition('[')[0].split()) or (
            '...' not in operands and count > len(operands.split())):
        raise ValueError(f'wrong {app} {command} arity: expected {usage}')
    if '...' in operands:
        return
    options = dict(re.findall(r'(--[\w-]+)(?: ([A-Z_0-9]+|\{[^}]+\}))?', usage))
    required = set(re.findall(r'--[\w-]+', usage.partition('[')[0]))
    rest = iter(args[count:])
    for key in rest:
        if key not in options:
            raise ValueError(f'unknown {app} {command} option: {key}')
        required.discard(key)
        if options[key]:
            value = next(rest, None)
            if not value or value.startswith('--'):
                raise ValueError(f'missing {app} {command} value for {key}')
            choice = options[key]
            if choice.startswith('{') and value not in choice[1:-1].split('|'):
                raise ValueError(f'expected {key} {choice}, got {value}')
    if required:
        raise ValueError(f'missing {app} {command} options: {sorted(required)}')


def invocation(app, args):
    if app == 'test-terraform':
        if args:
            raise ValueError(f'unexpected test-terraform arguments: {args}')
        return
    if len(args) < 2 or args.pop(0) != '--':
        raise ValueError(f'missing -- or arguments for {app}')
    if app == 'deploy-ec2':
        profile = args.pop(0)
        if profile not in ('nixos-ha', 'managed-ec2', '$profile') or not args:
            raise ValueError(f'expected EC2 profile and command: {profile} {args}')
        command = args.pop(0)
        deploy_args(app, command, args)
        if command in ('fleet', 'static'):
            if (command, args[2]) not in (('fleet', '$@'), ('static', 'ACTION')):
                action(command, args[2])
    elif app == 'deploy-eks-fleet':
        options = {}
        while len(args) >= 2 and args[0] in ('--state-dir', '--context'):
            key, value, *args = args
            if not value or value.startswith('--'):
                raise ValueError(f'missing EKS value for {key}')
            options[key] = value
        if not options.get('--context') or not args:
            raise ValueError('missing EKS context or command')
        deploy_args(app, args[0], args[1:])
    elif app == 'check-ec2-termination' and len(args) != 1:
        raise ValueError('expected one termination binding')
    elif app == 'upgrade-history' and args != ['$@']:
        action('history_tool', args[0])


def cli_cases():
    tree = ast.parse(Path('tests/upstream-recovery/diagnose.py').read_text())
    choices, = (kw.value for node in ast.walk(tree) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and node.func.attr == 'add_argument'
                and ast.literal_eval(node.args[0]) == 'case' for kw in node.keywords if kw.arg == 'choices')
    return ast.literal_eval(choices)


CASES = cli_cases()
FLEET_OPERANDS = set(re.findall(r"sub\.add_parser\('([\w-]+)'\)\.add_argument\(",
                                Path('modules/ec2/distributed.py').read_text()))


def check_commands(code, targets):
    aliases = r'(?:^|[;(&|]|\bthen)\s*(fleet|history_tool|deploy-eks-fleet)\s+([^\s);&|]+)'
    for line in code.replace('\\\n', ' ').splitlines():
        if line.lstrip().startswith('#'):
            continue
        if 'nix build ' in line:
            for target in re.findall(r'\.#([\w-]+)(?:\s|$|\))', line):
                if target not in targets['packages']:
                    raise ValueError(f'unknown package: {target}')
        for run in re.finditer(r'\bnix run\s+[^;&|]*?\.#([^\s;&|]+)([^;&|]*)', line):
            app, arguments = run.groups()
            if app == 'deploy-*' and not arguments:
                continue
            if app not in targets['apps']:
                raise ValueError(f'unknown app: {app}')
            invocation(app, shlex.split(arguments, comments=True))
        for alias in re.finditer(aliases, line):
            cmd, word = alias.groups()
            action(cmd, word)
            if cmd == 'fleet' and word in FLEET_OPERANDS:
                args = re.split(r'[;&|)]', line[alias.end():], 1)[0]
                if len(shlex.split(args, comments=True)) != 1:
                    raise ValueError(f'expected one fleet {word} operand')
        probe = re.search(r'(?:tests/upstream-recovery/diagnose\.py|"\$probe")\s+\S+\s+(\S+)', line)
        if probe and probe[1] not in CASES:
            raise ValueError(f'unknown diagnostic case: {probe[1]}')
        for path in re.findall(r'\bpython3\s+(?:-[IB]+\s+)*((?:tests|modules)/[\w./-]+)', line):
            if not Path(path).exists():
                raise ValueError(f'unknown Python program: {path}')


def check_interfaces(pages, targets):
    runs = set(re.findall(r'\bnix run [^\n`]*?\.#([\w-]+)', '\n'.join(pages.values())))
    if missing := set(targets['apps']) - runs:
        raise ValueError(f'no documented invocation: {sorted(missing)}')

    # In the controller check list, bare check names are used in place of
    # full .#checks.x86_64-linux.* installables. Likewise EC2 retry rows
    # use bare actions rather than complete fleet commands.
    testing = pages['docs/testing.md']
    checklist = testing.split('### Configuration and controller checks\n')[1].split('\n## ')[0]
    # Only subjects of bullets/sentences are targets, not tools or flags in
    # their descriptions. Some bullets describe a pair of related checks.
    subjects = re.findall(r'(?:^- |\. )(`[^`]+`(?: and `[^`]+`)?)', checklist, re.M)
    labels = set(re.findall(r'`([a-z][a-z0-9-]+)`', ' '.join(subjects)))
    lint = re.search(r'Use the (.*?) checks for verification', testing)
    if lint:
        labels.update(re.findall(r'`([\w-]+)`', lint[1]))
    if unknown := labels - set(targets['checks']):
        raise ValueError(f'unknown checks in testing guide: {sorted(unknown)}')
    ec2 = pages['docs/ec2.md']
    table = ec2.split('| Boundary | Safe next action |\n')[1].split('\n\n')[0]
    for row in table.splitlines():
        for command in re.findall(r'`([^`]+)`', row.split('|')[1]):
            action('fleet', command)
    eks = pages['examples/eks-fleet/README.md']
    table = eks.partition('| Latest winning assignment, pending request | Action |\n')[2].split('\n\n')[0]
    replans = set(re.findall(r'^\| [^|]+ \| `([^`]+)`', table, re.M))
    expected = {cmd for cmd in ACTIONS['deploy-eks-fleet'] if cmd.startswith('replan-')}
    if replans != expected:
        raise ValueError(f'EKS recovery table disagrees with deploy-eks-fleet: {replans ^ expected}')
