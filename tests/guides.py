"""Offline recipe examples. Parse Markdown and Bash; never execute a snippet."""
import json
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

sys.path.insert(0, 'tests/acceptance')
import run

MARKDOWN = MarkdownIt('commonmark').enable('table')
HISTORY = {Path('PLAN.md'), Path('WIP.md')}
EC2 = runpy.run_path('modules/ec2/cli.py')
PIN = run.compare.locked_pin()['rev']


def destination(page, href):
    # Lychee handles files and anchors. Only enforce repository-specific scope here.
    url = urlsplit(href)
    if url.scheme == 'https' and url.netloc:
        parts = unquote(url.path).strip('/').split('/')
        if url.hostname == 'github.com' and len(parts) >= 2 and parts[1].lower() == 'hydra':
            assert len(parts) >= 4 and parts[:2] == ['ConnorBaker', 'hydra'], href
            assert parts[2] in ('blob', 'tree') and parts[3] == PIN and '..' not in parts, href
        return
    path = Path(unquote(url.path))
    dest = (page.parent / path if url.path else page).resolve().relative_to(Path.cwd())
    assert not url.scheme and not url.netloc and not path.is_absolute(), (page, href)
    return dest


def calls(code):
    # shfmt's AST has byte offsets for argv, excluding redirects and comments.
    raw = code.encode()
    result = []

    def collect(node):
        if node.get('Type') == 'CallExpr' and node.get('Args'):
            words = [raw[w['Pos']['Offset']:w['End']['Offset']].decode() for w in node['Args']]
            result.append([shlex.split(w)[0] for w in words])
        elif node.get('Type') == 'FuncDecl' and node['Name']['Value'] in ('fleet', 'accept'):
            [stmt] = node['Body']['Cmd']['Stmts']
            assert stmt['Cmd']['Type'] == 'CallExpr'
            args = stmt['Cmd']['Args']
            assert raw[args[-1]['Pos']['Offset']:args[-1]['End']['Offset']] == b'"$@"', node['Name']
        return node

    tree = subprocess.check_output(['shfmt', '-ln', 'bash', '--to-json'], input=raw)
    json.loads(tree, object_hook=collect)
    return result


def check_argv(argv, targets, workloads, apps, *, profile=None):
    command, *args = argv
    if command == 'accept':
        parsed = run.parse(['--state', 'unused', *args])
        if parsed.phase in workloads:
            run.select(workloads[parsed.phase], parsed.names)
    elif command == 'fleet':
        for name in ([profile] if profile else ['managed-ec2', 'nixos-ha']):
            EC2['parse_deploy']([name, 'fleet', 'file', 'state', *args])
    elif command in ('admission', 'register-initial'):
        EC2['parse_deploy'](['nixos-ha', 'static', 'file', 'state', command,
                             *('a' * 32 if a == 'ID' else a for a in args)])
    elif command == 'python3':
        for name in args:
            if name.endswith('.py') and name.startswith(('tests/', 'examples/', 'modules/')):
                assert Path(name).is_file() and '..' not in Path(name).parts, name
    elif command.startswith('.#'):
        check_argv(['nix', 'build', *argv], targets, workloads, apps)
    elif command == 'nix' and args:
        if '--expr' in args:
            parse_nix(args[args.index('--expr') + 1])
        for i, arg in enumerate(args):
            if not arg.startswith('.#'):
                continue
            label = arg[2:]
            if args[0] == 'build':
                prefix = 'checks.x86_64-linux.'
                if label.startswith(prefix):
                    names = label.removeprefix(prefix).removeprefix('{').removesuffix('}').split(',')
                    assert set(names) <= set(targets['checks']), label
                else:
                    assert label in targets['packages'], label
            elif args[0] == 'run':
                assert label in targets['apps'], label
                apps.add(label)
                if label == 'test-terraform':
                    assert not args[i+1:]
                    continue
                assert args[i+1] == '--', argv
                params = args[i+2:]
                if label == 'deploy-eks-fleet':
                    digest = 'example.invalid/worker@sha256:' + 'a' * 64
                    sample = {f'$repo@$(cat $fleet/{role}.digest)': digest for role in ('control', 'worker')}
                    subprocess.run(['bash', '--noprofile', '--norc', '-ec',
                                    'source scripts/deploy-eks-fleet.sh; parse_eks "$@"', 'guide',
                                    *(sample.get(v, v) for v in params)], check=True, timeout=10)
                elif label == 'deploy-ec2':
                    platform, *params = params
                    if platform == '$profile' and params[0] == 'fleet':
                        assert params == ['fleet', '$file', '$state', '$@'], argv
                        params[-1] = 'verify'
                    if params == ['static', 'DEPLOYMENT.json', 'STATE', 'ACTION']:
                        params[-1] = 'verify'
                    for name in (['nixos-ha', 'managed-ec2'] if platform == '$profile' else [platform]):
                        EC2['parse_deploy']([name, *params])
                else:
                    assert label == 'check-ec2-termination' and len(params) == 1 and not params[0].startswith('-')
    else:
        assert command != 'history_tool', 'retired history tool'


def parse_nix(code):
    subprocess.run(['nix-instantiate', '--parse', '-'], input=code, text=True, check=True, stdout=subprocess.DEVNULL)


def audit(targets):
    run.compare.check_plan()
    pages = set(Path().rglob('*.md')) - HISTORY
    subprocess.run(['lychee', '--offline', '--include-fragments', '--no-progress', *sorted(pages)], check=True)
    inventory = run.matrix.host_targets(run.matrix.read_scenarios())
    workloads = run.workloads({name: None for names in inventory.values() for name in names})
    todo, visited, apps, limits = {Path('README.md')}, set(), set(), {}
    while todo:
        page = todo.pop()
        visited.add(page)
        for node in SyntaxTreeNode(MARKDOWN.parse(page.read_text())).walk():
            if node.type in ('link', 'image'):
                dest = destination(page, node.attrs['href' if node.type == 'link' else 'src'])
                if dest in pages - visited:
                    todo.add(dest)
            elif node.type == 'fence' and node.info == 'nix':
                parse_nix(node.content)
            elif node.type == 'fence' and node.info in ('sh', 'shell', 'bash'):
                for argv in calls(node.content):
                    check_argv(argv, targets, workloads, apps)
            elif node.type == 'code_inline' and node.content.startswith(('.#', 'nix run ', 'nix build ', 'fleet ', 'accept ',
                                                                        'admission ', 'register-initial ', 'python3 ', 'history_tool ')):
                argv = shlex.split(node.content)
                profile = 'managed-ec2' if argv[0] == 'fleet' and argv[1] in EC2['CAPACITY'] else None
                check_argv(argv, targets, workloads, apps, profile=profile)
            elif page == Path('docs/testing.md') and node.type == 'table':
                header = [n.content for n in node.children[0].walk() if n.type == 'inline']
                if header[:1] == ['Cases']:
                    for row in node.children[1].children:
                        run.select(workloads['builds'], [n.content for n in row.children[0].walk() if n.type == 'code_inline'])
                if header[:2] != ['Selection', 'GiB']:
                    continue
                for row in node.children[1].children:
                    names = [n.content.removeprefix('accept guests ') for n in row.children[0].walk() if n.type == 'code_inline']
                    sizes = [int(n) for n in row.children[1].children[0].content.split('/')]
                    for name, size in zip(names, sizes * len(names) if len(sizes) == 1 else sizes, strict=True):
                        assert name not in limits, name
                        limits[name] = size
    assert visited == pages, pages - visited
    assert apps == set(targets['apps']), apps
    assert limits == run.INVENTORY_GUESTS | {n: run.GUESTS[n] for n in ('ha-roster', 'eks-roster')}, limits
    print(f'{len(visited)} active guides: links, shell/Nix syntax, operator examples and guest limits')


if __name__ == '__main__':
    try:
        audit(json.loads(sys.argv[1]))
    except SystemExit as error:
        # argparse --help exits with zero but leaves the other examples unchecked.
        raise ValueError('example did not parse as an invocation') from error
