"""Repository boundary checks. Run on the Git-filtered flake source, never a live deployment."""
import ast
from collections import Counter
import json
from pathlib import Path
import re
import runpy
import subprocess


# Budgets for the remaining wrappers. Count literal newlines in parsed Nix
# expressions (not lines of Nix or lines in external programs). Keep exceptions
# local and shrink them as wrappers go away. Each allowance can be used once.
LIMITS = {
    'examples/eks-fleet/image.nix': [21],                # nginx data
    'modules/nixos/patroni.nix': [42],                   # health and promotion probes
    'modules/nixos/static-role.nix': [17],               # systemd phase dispatch
    'tests/ec2/replay.nix': [29],                        # substitutions and fixture assembly
    'tests/eks/k3s-test.nix': [31],                      # VM-only replan adapter
    'tests/fleet/infra.nix': [18],                       # local TLS fixture
    'tests/fleet/postgres/default.nix': [45, 23, 18],  # database setup, client and wrapper probes
    'tests/systemd-fleet/capacity.nix': [36],            # mock cloud CLI
    'tests/systemd-fleet/default.nix': [22],             # machine bridge
    'tests/probes/scale-in/default.nix': [14],  # proxy configuration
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


def hydra_source(path, text, revision=None):
    # Keep one portable input. A second getFlake can fetch a different
    # release even with a perfectly good single-input lock file.
    if path == 'flake.nix':
        declaration = rf'\bhydra\.url\s*=\s*"github:ConnorBaker/hydra/{revision}"\s*;'
        text, replaced = re.subn(declaration, '', text, count=1)
        if not replaced:
            raise ValueError('missing pinned Hydra input declaration')
        if re.search(r'\burl\s*=\s*"(?:path:|git\+file:|\.{0,2}/)', text):
            raise ValueError('nonportable local flake input')
    # External sources belong in the flake inputs, never an ad hoc Nix fetch.
    if path.endswith('.nix') and re.search(r'\bfetch(?:Git|Tree|FromGitHub|FromGitLab|Tarball|url)\b', text):
        raise ValueError('direct source fetch outside the lock')
    if re.search(r'(?:github:|github\.com[:/])ConnorBaker/hydra(?![-\w])', text, re.I):
        raise ValueError('extra Hydra source reference')

    if path.endswith('.nix'):
        # ../hydra is the local module from modules/ec2, but an external
        # checkout from the repository root. Do not consult the filesystem.
        for prefix in re.findall(r'((?:\.\./)+)hydra\b(?!-)', text):
            if prefix.count('/') > len(Path(path).parent.parts):
                raise ValueError('Hydra source outside the repository')
        if (re.search(r'\bgroupedPostgres(?:\s*\+|\}/)', text)
                or re.search(r'\b(?:import|readFile)\s+(?:\.\.?/)+(?:modules/)?hydra/grouped/\w', text)):
            raise ValueError('private grouped model file')
    # Service names passed to interpreterFor are identifiers; ${hydra}/...
    # instead reads the checkout. Use the public model or a packaged command.
    if path.endswith('.lean.inc') or '.lean.inc' in text:
        raise ValueError('spliced Lean fragment')
    if path.endswith('.py'):
        strings = (n.value for n in ast.walk(ast.parse(text))
                   if isinstance(n, ast.Constant) and isinstance(n.value, str))
        if any(re.search(r'\.lean\b|lean-tests/', s) for s in strings):
            raise ValueError('Lean source in Python')
    if path.endswith(('.nix', '.sh')) and (
            re.search(r'\$(?:\{(?:inputs\.)?hydra\}|hydra)/|\bhydra\.outPath\b|\breadFile\b[^;]*?\.lean\b', text)
            or re.search(r'\.\./hydra/(?:docs/manual|services|packages)/', text)
            or 'lean-tests/' in text or 'packages/control/' in text or 'packages/storage/' in text):
        raise ValueError('Hydra source extraction')


# Transitional, literal schema.object references only. These belong in
# Hydra's grouped PostgreSQL adapter. Shrink the allowance as consumers
# move; never refresh it from the checkout being tested. Test oracles are
# independent and may inspect tables directly.
_PRIVATE_OBJECT = re.compile(r'(?<![./])\b(hydra_[a-z_]\w*)\b"?\s*\.\s*"?([a-z_]\w*)', re.I)


def private_sql(files, limits):
    # Quoted names also occur inside Python, shell and Nix string literals.
    # Keep the per-file inventory exact so deleted reads leave no allowance.
    for path in sorted(files.keys() | limits.keys()):
        text = files.get(path, '').replace(r'\"', '"')
        actual = Counter(f'{schema}.{name}'.lower() for schema, name in _PRIVATE_OBJECT.findall(text))
        allowed = Counter(limits.get(path, {}))
        if extra := actual - allowed:
            raise ValueError(f'new private Hydra SQL references in {path}: {dict(extra)}')
        if stale := allowed - actual:
            raise ValueError(f'remove obsolete private SQL allowance for {path}: {dict(stale)}')


def dependencies(path, text):
    # Only the mock-plan app may bind the EC2 test fixtures. Keep the
    # shared package declarations and both deployers free of those paths.
    if path == 'scripts/test-terraform.sh':
        text = text.replace('readonly EC2_TESTS="$RECIPE_SOURCE/tests/ec2"', '', 1)
    elif 'EC2_TESTS' in text:
        raise ValueError('runtime depends on tests')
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
    refuse('spliced Lean', hydra_source, 'tests/extra.lean.inc', '')
    refuse('Lean source', hydra_source, 'tests/probe.py', 'src = f"{rev}:lean-tests/{name}.lean"')
    refuse('Lean source', hydra_source, 'tests/sql.py', 'p = Path("packages/control/Queue.lean")')
    refuse('private grouped', hydra_source, 'site.nix', 'import (groupedPostgres + "/evaluation.nix")')
    refuse('private grouped', hydra_source, 'site.nix', 'readFile "${hydra.lib.groupedPostgres}/roster-plan.json"')
    hydra_source('site.nix', '(import groupedPostgres).journalSlots { inherit lib spec sharedEvaluation; }')
    refuse('Hydra source', hydra_source, 'tests/timing.nix', 'p: builtins.readFile "${hydra}/${p}"')
    refuse('Hydra source', hydra_source, 'tests/extract.nix', 'lib.readFile ./Service.lean')
    refuse('Hydra source', hydra_source, 'tests/config.nix', '${hydra}/docs/manual/HydraDocs/Autoscaling.lean')
    refuse('Hydra source', hydra_source, 'tests/tool.sh', 'grep foo ${hydra}/services/Main.lean')
    refuse('Hydra source', hydra_source, 'tests/loader.nix', 'src = hydra.outPath + "/services/Main.lean";')
    url = 'github:ConnorBaker/hydra/' + '7' * 40
    fetch = f'builtins.getFlake "{url}"'
    refuse('extra Hydra', hydra_source, 'nix/fixtures.nix', fetch)
    refuse('extra Hydra', hydra_source, 'flake.nix', f'hydra.url = "{url}"; also = {fetch};', '7' * 40)
    refuse('missing pinned', hydra_source, 'flake.nix', 'hydra.url = "path:../hydra";', '7' * 40)
    refuse('direct source fetch', hydra_source, 'extra.nix',
           'pkgs.fetchFromGitHub { owner = "ConnorBaker"; repo = "hydra"; rev = "other"; }')
    refuse('Hydra source', hydra_source, 'tests/tool.sh', 'grep foo "$hydra/services/Main.lean"')
    refuse('nonportable', hydra_source, 'flake.nix', f'hydra.url = "{url}"; prior.url = "path:../hydra";', '7' * 40)
    refuse('Hydra source', hydra_source, 'tests/sibling.sh', 'cat ../hydra/services/scheduler/Main.lean')
    refuse('Hydra source', hydra_source, 'tests/manual.nix', '../hydra/docs/manual/HydraDocs/Deployment.lean')
    refuse('Hydra source', hydra_source, 'nix/renderer.nix', 'import ../../hydra/lib/grouped-postgres')
    refuse('Hydra source', hydra_source, 'tests/probe.nix', 'builtins.getFlake "path:../../hydra"')
    refuse('private grouped', hydra_source, 'tests/fixture.nix', 'import ../modules/hydra/grouped/evaluation.nix')
    hydra_source('examples/eks/config.nix', 'import ../../modules/hydra/grouped')
    hydra_source('modules/ec2/inventory.nix', 'import ../hydra/demo.nix')
    hydra_source('flake.nix', f'hydra.url = "{url}";', '7' * 40)
    hydra_source('tests/acceptance/fixture.nix', 'builtins.getFlake (env "EXAMPLES_REF")')
    hydra_source('tests/driver.py', 'cmd = lab.lean("client")')
    hydra_source('tests/fixture.nix', 'runtime.interpreterFor [ "services/example/Main.lean" ]')
    reader = 'modules/reader.sql'
    allowance = {reader: {'hydra_resource_reserved.slot_grants': 1}}
    query = 'SELECT * FROM hydra_resource_reserved.slot_grants;'
    private_sql({reader: query}, allowance)
    private_sql({reader: 'SELECT * FROM fleet_evidence.balances'}, {})
    private_sql({'site.tf': 'aws_instance.hydra_worker.id', 'site.nix': './hydra_boot.py'}, {})
    refuse('remove obsolete', private_sql, {}, allowance)
    refuse('remove obsolete', private_sql, {reader: ''}, allowance)
    refuse('new private', private_sql, {reader: query * 2}, allowance)
    refuse('new private', private_sql, {reader: query.replace('slot_grants', 'pool')}, allowance)
    refuse('new private', private_sql, {reader: query, 'modules/copy.py': 'sql = "' + query + '"'}, allowance)
    refuse('new private', private_sql, {'scripts/extra.sh': 'SELECT * FROM "HYDRA_NEW" . "table"'}, {})
    refuse('new private', private_sql, {'reader.py': r'query = "SELECT * FROM \"hydra_new\".\"tasks\""'}, {})
    refuse('runtime depends', dependencies, 'nix/new.nix', 'cp -r ${../tests} $out')
    for stmt in ('python3 -m tests.fleet.smoke', "python3 -c 'from tests.runner import run'"):
        refuse('runtime depends', dependencies, 'scripts/deploy.sh', stmt)
    for stmt in ('import os, tests.fixture', 'from ..tests.fixture import run', 'import_module("tests.fixture")'):
        refuse('runtime depends', dependencies, 'scripts/deploy.py', stmt)
    refuse('runtime depends', dependencies, 'nix/apps.nix', 'cp ${../tests/fleet/client.py} $out')
    # A fixture binding accidentally placed on a deployment app must fail.
    refuse('runtime depends', dependencies, 'nix/apps.nix',
           'readonly EC2_TESTS=${lib.escapeShellArg "${source}/tests/ec2"}')
    refuse('runtime depends', dependencies, 'scripts/deploy-ec2.sh', 'test -f "$EC2_TESTS/plan.nix"')
    refuse('runtime depends', dependencies, 'modules/ec2/runner.py', 'from tests.runner import run')
    refuse('shared model', dependencies, 'modules/hydra/model.nix', 'import ../../examples/eks-fleet/f.nix')
    for text in ('from fixtures import *', 'exec(source)', 'def f():\n    global machines', 'globals()[name]'):
        refuse('implicit module', module, text)


def sources():
    # A local checkout can contain ignored operator state and other checkouts.
    if Path('.git').exists():
        tracked = subprocess.check_output(['git', 'ls-files', '-z'], text=True)
        # Read working files, not old index entries from an unstaged move.
        return [path for name in tracked.split('\0') if name and (path := Path(name)).is_file()]
    if Path.cwd().parent != Path('/nix/store') or not Path('flake.nix').is_file():
        raise RuntimeError('run at the Git root or on the filtered Nix source')
    return sorted(p for p in Path('.').rglob('*') if p.is_file())


def main():
    paths = [p for p in sources() if not p.is_symlink()]
    pin = runpy.run_path('tests/baseline/compare.py')['locked_pin']()
    for path in paths:
        if path != Path('tests/architecture.py') and path.suffix in {'.py', '.nix', '.sh', '.inc'}:
            try:
                hydra_source(str(path), path.read_text(), pin['rev'])
            except ValueError as error:
                raise ValueError(f'{path}: {error}') from error
    files = {str(path): path.read_text() for path in paths if path.suffix == '.nix'}
    for name, expr in parse(files).items():
        try:
            check_nix(name, files[name], expr)
        except ValueError as error:
            raise ValueError(f'{name}: {error}') from error
    code = {'.py', '.sh', '.nix', '.sql', '.tf', '.jq', '.hcl'}
    runtime = {str(p): p.read_text() for p in paths if p.parts[0] != 'tests' and p.suffix in code
               and str(p) not in ('nix/checks.nix', 'nix/fixtures.nix')}
    private_sql(runtime, json.loads(Path('tests/baseline/private-sql.json').read_text()))
    for name, text in runtime.items():
        try:
            dependencies(name, text)
        except ValueError as error:
            raise ValueError(f'{name}: {error}') from error
    for path in paths:
        if path.parts[0] == 'tests' and path.suffix == '.py' and path != Path('tests/architecture.py'):
            try:
                module(path.read_text())
            except ValueError as error:
                raise ValueError(f'{path}: {error}') from error
    negative_controls()
    print(f'{len(files)} Nix files, import boundaries, private SQL and negative controls passed')


if __name__ == '__main__':
    main()
