"""Repository boundary checks. Run on the Git-filtered flake source, never a live deployment."""
import ast
from pathlib import Path
import re
import subprocess


# Budgets for the remaining wrappers. Count literal newlines in parsed Nix
# expressions (not lines of Nix or lines in external programs). Keep exceptions
# local and shrink them as wrappers go away. Each allowance can be used once.
LIMITS = {
    'examples/eks-fleet/image.nix': [21],                # nginx data
    'modules/nixos/cache-publisher/test.nix': [35],      # two-machine cache VM smoke test
    'modules/nixos/patroni.nix': [42],                   # health and promotion probes
    'modules/nixos/static-role.nix': [17],               # systemd phase dispatch
    'nix/checks.nix': [15],                              # packaged binary probes
    'tests/ec2/replay.nix': [29],                        # substitutions and fixture assembly
    'tests/eks/k3s-test.nix': [48, 31],                  # VM-only install and replan adapters
    'tests/fleet/infra.nix': [18],                       # local TLS fixture
    'tests/fleet/postgres/default.nix': [45, 28, 18, 14],  # database setup, client and wrapper probes
    'tests/systemd-fleet/capacity.nix': [36],            # mock cloud CLI
    'tests/systemd-fleet/default.nix': [22],             # machine bridge
    'tests/upstream-recovery/budget-renderer.nix': [14],  # candidate-only Nix overlay
    'tests/upstream-recovery/scale-in/default.nix': [14],  # proxy configuration
}


def parse(files):
    # One parse, no imports evaluated. Nix canonicalizes indented strings,
    # escaped newlines and interpolations. Keep boundaries between expressions.
    code = ''.join(f'boundary{i:04d} = (\n{text}\n);\n' for i, text in enumerate(files.values()))
    result = subprocess.check_output(['nix-instantiate', '--store', 'dummy://', '--parse', '-'],
                                     input='{\n' + code + '}\n', text=True)
    blocks = re.split(r'\bboundary\d{4} = ', result)[1:]
    return dict(zip(files, blocks, strict=True))


def spans(expr):
    stack = [0]
    for token in re.findall(r'"(?:[^"\\]|\\.)*"|[(){};]', expr):
        if token in '({':
            stack.append(0)
        elif token in ')};':
            count = stack.pop()
            if count >= 14:
                yield count
            if token == ';':
                stack.append(0)
        else:
            stack[-1] += token.count(r'\n')


def check_nix(path, raw, parsed):
    if re.search(r'\breadFile\b[^;]*?\.py\b|\bmap\s+(?:builtins\.)?readFile\b', raw):
        raise ValueError('Python concatenation')
    if re.search(r'\b(?:exec|eval|globals)\s*\(', raw):
        raise ValueError('dynamic Python fragment')
    # A newline list can hide an arbitrarily large program behind one separator.
    # Keep declarative joins, but not inline scripts assembled this way.
    program = r'\b(?:text|script|driver|testScript|preStart|postStart|buildPhase|installPhase)\s*='
    join = r'\b(?:concatLines|concatStringsSep\s+"\\n")\s*\['
    writer = r'\b(?:writeShellScript(?:Bin)?|runCommand(?:Local)?)\b'
    if re.search(f'(?:{program}|{writer})' + r'[^;]*?' + join, raw):
        raise ValueError('list-built program')
    sizes = sorted(spans(parsed), reverse=True)
    allowed = LIMITS.get(path, [])
    if len(sizes) > len(allowed) or any(n > m for n, m in zip(sizes, allowed)):
        raise ValueError(f'embedded program: {sizes}, allowed: {allowed}')


def dependencies(path, text):
    # Exempt only the three test commands, never the deployers in these files.
    for binding in {
        'nix/apps.nix': ['readonly EC2_PLAN=${lib.escapeShellArg "${source}/tests/ec2/plan.nix"}'],
        'nix/packages.nix': ['postgres-linkage = import ../tests/fleet/postgres-linkage.nix',
                             '(import ../tests/fleet/scheduler-timing.nix { inherit hydra pkgs; }).typecheck'],
    }.get(path, []):
        text = text.replace(binding, '', 1)
    imports = []
    if path.endswith('.py'):
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                imports.extend(item.name for item in node.names)
            if isinstance(node, ast.ImportFrom):
                imports.extend([node.module or '', *(item.name for item in node.names)])
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                imports.append(node.value)

    def references(name):
        return bool(re.search(rf'/{name}\b|\b{name}/', text)
                    or re.search(rf'(?:\bfrom|\bimport|-m)\s+\.*{name}\b', text)
                    or any(name in item.split('.') for item in imports))

    if references('tests'):
        raise ValueError('runtime depends on tests')
    if path.startswith('modules/hydra/') and references('examples'):
        raise ValueError('shared model depends on example')


def module(text):
    for node in ast.walk(ast.parse(text)):
        if (isinstance(node, ast.Global) or isinstance(node, ast.alias) and node.name == '*'
                or isinstance(node, ast.Name) and node.id in ('exec', 'globals')):
            raise ValueError(f'implicit module state on line {node.lineno}')


def negative_controls():
    def refuse(reason, fn, *args):
        try:
            fn(*args)
        except ValueError as error:
            if str(error).startswith(reason):
                return
            raise
        raise AssertionError(f'accepted {reason}')

    cases = [
        ('embedded program', "pkgs: { text = ''\n" + 'echo ${pkgs.nix}\n' * 16 + "''; }"),
        ('embedded program', '{ testScript = "' + 'worker.start()\\n' * 16 + '"; }'),
        ('Python concatenation', 'builtins.readFile\n ./bootstrap.py + builtins.readFile ./driver.py'),
        ('Python concatenation', 'map builtins.readFile [\n ./a.py ./b.py ]'),
        ('dynamic Python', "{ testScript = ''exec(open('${./helper.py}').read())''; }"),
        ('list-built program', 'lib: { testScript = lib.concatStringsSep "\\n" [ "a" "b" ]; }'),
        ('list-built program', 'lib: { text = lib.concatLines [ "a" "b" ]; }'),
        ('Python concatenation', 'let parts = [ ./a.py ./b.py ]; in map builtins.readFile parts'),
        ('list-built program', 'p: p.writeShellScript "probe" (p.lib.concatLines [ "a" "b" ])'),
        ('list-built program', 'p: p.runCommand "probe" {} (p.lib.concatStringsSep "\\n" [ "a" "b" ])'),
    ]
    nix = {f'test{i}.nix': raw for i, (_, raw) in enumerate(cases)}
    for (name, expr), (reason, raw) in zip(parse(nix).items(), cases, strict=True):
        refuse(reason, check_nix, name, raw, expr)
    refuse('runtime depends', dependencies, 'nix/new.nix', 'cp -r ${../tests} $out')
    for stmt in ('python3 -m tests.fleet.smoke', "python3 -c 'from tests.runner import run'"):
        refuse('runtime depends', dependencies, 'scripts/deploy.sh', stmt)
    for stmt in ('import os, tests.fixture', 'from ..tests.fixture import run', 'import_module("tests.fixture")'):
        refuse('runtime depends', dependencies, 'scripts/deploy.py', stmt)
    refuse('runtime depends', dependencies, 'nix/apps.nix', 'cp ${../tests/fleet/client.py} $out')
    refuse('runtime depends', dependencies, 'modules/ec2/runner.py', 'from tests.runner import run')
    refuse('shared model', dependencies, 'modules/hydra/model.nix', 'import ../../examples/eks-fleet/f.nix')
    for text in ('from fixtures import *', 'exec(source)', 'def f():\n    global machines', 'globals()[name]'):
        refuse('implicit module', module, text)


def sources():
    # A local checkout can contain ignored operator state and other checkouts.
    if Path('.git').exists():
        tracked = subprocess.check_output(['git', 'ls-files', '-z'], text=True)
        return [Path(name) for name in tracked.split('\0') if name]
    if Path.cwd().parent != Path('/nix/store') or not Path('flake.nix').is_file():
        raise RuntimeError('run at the Git root or on the filtered Nix source')
    return sorted(p for p in Path('.').rglob('*') if p.is_file())


def main():
    paths = [p for p in sources() if not p.is_symlink()]
    files = {str(path): path.read_text() for path in paths if path.suffix == '.nix'}
    for name, expr in parse(files).items():
        try:
            check_nix(name, files[name], expr)
        except ValueError as error:
            raise ValueError(f'{name}: {error}') from error
    code = {'.py', '.sh', '.nix', '.sql'}
    for path in paths:
        if path.parts[0] == 'tests' or str(path) in ('nix/checks.nix', 'nix/fixtures.nix'):
            continue
        if path.is_file() and path.suffix in code:
            try:
                dependencies(str(path), path.read_text())
            except ValueError as error:
                raise ValueError(f'{path}: {error}') from error
    for path in paths:
        if path.parts[0] == 'tests' and path.suffix == '.py' and path != Path('tests/architecture.py'):
            try:
                module(path.read_text())
            except ValueError as error:
                raise ValueError(f'{path}: {error}') from error
    negative_controls()
    print(f'{len(files)} Nix files, import boundaries and negative controls passed')


if __name__ == '__main__':
    main()
