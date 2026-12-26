"""Offline checks for the repository's Markdown conventions. Never run a snippet."""
import json
import re
import runpy
import subprocess
import sys
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from commands import check_commands, check_interfaces, check_targets
from defaults import check_defaults

ROOT = Path.cwd()
FROZEN = 'a1859a791e242a97aaa49de66d4771616bdbebed'
FENCE = re.compile(r'^```(\S+)\n(.*?)^```$', re.M | re.S)


@cache
def parse(language, code):
    # Neither parser evaluates its input. In particular --expr may contain
    # getFlake on an operator's sibling checkout, unavailable in the sandbox.
    command = (['nix-instantiate', '--parse', '-'] if language == 'nix'
               else ['bash', '--noprofile', '--norc', '-n'])
    result = subprocess.run(command, input=code, text=True, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, timeout=15)
    if result.returncode or (language != 'nix' and result.stderr):
        raise ValueError(f'{language} syntax: {result.stderr.strip()}')


def examples(text, targets):
    check_targets(text, targets)
    for match in FENCE.finditer(text):
        language, code = match.groups()
        if language in ('sh', 'bash', 'shell'):
            parse('bash', code)
            check_commands(code, targets)
            expressions = re.findall(r"--expr\s+'([^']*)'", code)
            if len(expressions) != code.count('--expr'):
                raise ValueError('use single-quoted literal --expr examples')
            for expression in expressions:
                parse('nix', expression)
                for path in re.findall(r'\bimport\s+(\./[^\s;]+)', expression):
                    if not Path(path).exists():
                        raise ValueError(f'missing Nix import: {path}')
        elif language == 'nix':
            parse('nix', code)
        elif language not in ('text', 'python', 'hcl', 'mermaid'):
            raise ValueError(f'unchecked fence language: {language}')
    prose = FENCE.sub('', text)
    if '```' in prose:
        raise ValueError('malformed or unclosed fence')
    for snippet in re.findall(r'`([^`\n]+)`', prose):
        if snippet.startswith(('nix build ', 'nix run ', 'fleet ', 'history_tool ', 'deploy-eks-fleet ')):
            check_commands(snippet, targets)
    return prose


def headings(text):
    # The guides use unique ATX headings and inline links, not HTML anchors.
    labels = re.findall(r'^#{1,6} (.+)$', text, re.M)
    slugs = {re.sub(r'[^\w -]', '', s.lower()).replace(' ', '-') for s in labels}
    if len(labels) != len(slugs) or not text.startswith('# ') or '\n# ' in text:
        raise ValueError('missing title or duplicate headings')
    return slugs


def links(page, text, anchors):
    destinations = re.findall(r'\]\(([^()\s]+)\)', text)
    if len(destinations) != text.count(']('):
        raise ValueError('malformed Markdown link')
    for href in destinations:
        url = urlsplit(href)
        if url.scheme == 'https' and url.netloc:
            # Frozen source references intentionally survive moves. Don't
            # resolve historical paths against HEAD or fetch remote content.
            if page == 'PLAN.md' and not href.startswith(
                    f'https://github.com/ConnorBaker/hydra-examples/blob/{FROZEN}/'):
                raise ValueError(f'unpinned plan link: {href}')
            continue
        target = (Path(page).parent / unquote(url.path)).resolve() if url.path else ROOT / page
        if (url.scheme or url.netloc or Path(unquote(url.path)).is_absolute()
                or not target.is_relative_to(ROOT) or not target.exists()):
            raise ValueError(f'broken link: {href}')
        dest = str(target.relative_to(ROOT))
        if url.fragment and unquote(url.fragment) not in anchors.get(dest, set()):
            raise ValueError(f'unknown anchor: {href}')
        if dest in anchors:
            yield dest


def audit(pages, targets):
    anchors, prose, edges = {}, {}, {}
    for name, text in pages.items():
        try:
            prose[name] = examples(text, targets)
            anchors[name] = headings(prose[name])
        except ValueError as error:
            raise ValueError(f'{name}: {error}') from error
    for name, text in prose.items():
        try:
            edges[name] = set(links(name, text, anchors))
        except ValueError as error:
            raise ValueError(f'{name}: {error}') from error
    reachable, todo = set(), {'README.md'}
    while todo:
        name = todo.pop()
        reachable.add(name)
        todo.update(edges[name] - reachable)
    if missing := pages.keys() - reachable:
        raise ValueError(f'unreachable from README: {sorted(missing)}')
    check_interfaces(pages, targets)
    check_defaults(pages)


def controls(pages, targets):
    # Mutate in memory, through the same audit. A failure for an unrelated
    # reason (e.g. accidentally breaking the fence) is not evidence.
    def reject(page, mutated, expected):
        try:
            audit({**pages, page: mutated}, targets)
        except ValueError as error:
            if expected not in str(error):
                raise
        else:
            raise ValueError(f'missed negative control: {expected}')

    for expected, addition in [
        ('broken link', '[bad](absent.md)'),
        ('unknown anchor', '[bad](WIP.md#absent)'),
        ('unknown target', '`.#checks.x86_64-linux.{treefmt,absent}`'),
        ('unknown fleet action', '`fleet absent`'),
        ('unknown history_tool action', 'history_tool absent'),
        ('unknown deploy-ec2 action', 'nix run .#deploy-ec2 -- managed-ec2 absent'),
        ('unknown deploy-eks-fleet status option', 'nix run .#deploy-eks-fleet -- --context c status --absent'),
        ('unknown deploy-eks-fleet action', 'nix run .#deploy-eks-fleet -- --context "$c" absent'),
        ('expected one fleet install operand', 'fleet install'),
        ('expected one termination binding', 'nix run .#check-ec2-termination -- binding extra'),
        ('unknown diagnostic case', 'python3 -IB tests/upstream-recovery/diagnose.py ../hydra absent'),
        ('bash syntax', 'if true; then'),
        ('nix syntax', "nix eval --expr 'let x = ; in x'"),
    ]:
        if not addition.startswith(('[', '`')):
            addition = f'```sh\n{addition}\n```'
        reject('README.md', pages['README.md'] + f'\n{addition}\n', expected)

    eks, managed = 'examples/eks-fleet/README.md', 'examples/managed-ec2/README.md'
    for page, before, after, expected in [
        ('README.md', 'one warm by default', 'nine warm by default', 'warm_workers'),
        ('docs/ec2.md', 'fleet checkpoint\n', 'fleet checkpoint && fleet absent\n', 'unknown fleet action'),
        ('docs/ec2.md', 'fleet checkpoint\n', 'fleet checkpoint || fleet absent\n', 'unknown fleet action'),
        (eks, '| `replan-lost`', '| `replan-absent`', 'EKS recovery table'),
        (eks, '--vanished-pod-uid "<VANISHED_POD_UID>" ', '', 'missing deploy-eks-fleet replan-lost options'),
        (managed, 'install "$node"', 'install', 'wrong deploy-ec2 install arity'),
        (eks, '--lane a ', '--lane neither ', 'expected --lane'),
        (eks, 'all cold at idle', 'all warm at idle', 'EKS idle capacity'),
        ('examples/nixos-ha/README.md', 'two independent workers', 'six independent workers', 'NixOS workers'),
        (eks, 'PostgreSQL 18', 'PostgreSQL 19', 'expected RDS PostgreSQL'),
        (managed, 'keeps one worker', 'keeps five workers', 'stale warm_workers claim'),
    ]:
        reject(page, pages[page].replace(before, after, 1), expected)


if __name__ == '__main__':
    runpy.run_path('tests/baseline/compare.py')['check_plan']()
    targets = json.loads(sys.argv[1])
    pages = {str(p): p.read_text() for p in sorted(Path('.').rglob('*.md'))}
    audit(pages, targets)
    controls(pages, targets)
    print(f'Checked {len(pages)} documents, links, commands, defaults and negative controls')
