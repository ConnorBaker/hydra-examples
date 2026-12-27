"""Offline checks for the repository's Markdown conventions. Never run a snippet."""
import json
import re
import subprocess
import sys
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path[:0] = ['tests/acceptance', 'tests/baseline']
import compare
from commands import check_commands, check_interfaces, check_targets
from defaults import check_defaults

ROOT = Path.cwd()
LOCK = json.loads(Path('flake.lock').read_text())
INPUTS = LOCK['nodes'][LOCK['root']]['inputs']
HYDRA = LOCK['nodes'][INPUTS['hydra']]['locked']
HISTORICAL = {'PLAN.md', 'WIP.md'}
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
        if snippet.startswith(('nix build ', 'nix run ', 'fleet ', 'history_tool ', 'deploy-eks-fleet ', 'accept ', 'python3 ',
                               'register-initial ', 'admission ')):
            check_commands(snippet, targets, inline=True)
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
            # Active Hydra links must resolve to the same revision as the services.
            if page != 'PLAN.md' and url.netloc == 'github.com':
                parts = url.path.strip('/').split('/')
                if (len(parts) >= 2 and parts[1] == HYDRA['repo'] and
                        (len(parts) < 4 or parts[0] != HYDRA['owner'] or parts[2] not in ('tree', 'blob')
                         or parts[3] != HYDRA['rev'])):
                    raise ValueError(f'stale Hydra pin: {href}')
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
        if dest in anchors and dest not in HISTORICAL:
            yield dest


def audit(pages, targets):
    anchors, prose, edges = {}, {}, {}
    for name, text in pages.items():
        if name in HISTORICAL:
            anchors[name] = headings(text)
            continue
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
    if missing := prose.keys() - reachable:
        raise ValueError(f'unreachable from README: {sorted(missing)}')
    check_interfaces({name: pages[name] for name in prose}, targets)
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
        ('invalid deploy-ec2 arguments', '`fleet absent`'),
        ('retired history_tool', 'history_tool absent'),
        ('invalid deploy-ec2 arguments', 'nix run .#deploy-ec2 -- managed-ec2 absent'),
        ('invalid deploy-eks-fleet arguments', 'nix run .#deploy-eks-fleet -- --context c status --absent'),
        ('invalid deploy-eks-fleet arguments', 'nix run .#deploy-eks-fleet -- --context "$c" absent'),
        ('invalid deploy-ec2 arguments', 'fleet install'),
        ('expected one termination binding', 'nix run .#check-ec2-termination -- binding extra'),
        ('unknown Python program', 'python3 -IB tests/upstream-recovery/diagnose.py ../hydra absent'),
        ('invalid deploy-ec2 arguments', 'nix run .#deploy-ec2 -- managed-ec2 fleet file state install'),
        ('invalid deploy-eks-fleet arguments', 'nix run .#deploy-eks-fleet -- --context c status --port 4 --port 5'),
        ('invalid acceptance selection', 'accept probes unknown'),
        ('invalid acceptance selection', 'accept builds systemd-fleet'),
        ('invalid acceptance selection', 'accept guests fleet-contracts'),
        ('bash syntax', 'if true; then'),
        ('nix syntax', "nix eval --expr 'let x = ; in x'"),
    ]:
        if not addition.startswith(('[', '`')):
            addition = f'```sh\n{addition}\n```'
        reject('README.md', pages['README.md'] + f'\n{addition}\n', expected)

    eks, managed = 'examples/eks-fleet/README.md', 'examples/managed-ec2/README.md'
    for page, before, after, expected in [
        ('README.md', f"`{HYDRA['rev'][:9]}`", '`wrong-pin`', 'Hydra pin'),
        ('docs/upstream.md', HYDRA['rev'], 'main', 'stale Hydra pin'),
        ('examples/nixos-ha/README.md', '`fleet_history`', '`static_fleet = null`', 'retired null layout'),
        ('docs/testing.md', '`grouped-patroni` | 28', '`grouped-patroni` | 20', 'wrong memory'),
        ('docs/testing.md', '`accept guests ha-roster` | 68', '`accept guests ha-roster` | many', 'wrong memory'),
        ('docs/testing.md', '58 / 76', '58 / 58', 'wrong memory'),
        ('docs/testing.md', '`fleet-contracts`,', '`removed-check`,', 'unknown build'),
        ('README.md', 'one warm by default', 'nine warm by default', 'warm_workers'),
        ('docs/ec2.md', 'managed-ec2 ]; then fleet track', 'nixos-ha ]; then fleet track', 'invalid deploy-ec2'),
        ('docs/ec2.md', '"$state" "$@";', '"$state" verify;', 'fleet wrapper'),
        ('docs/ec2.md', 'admissions >"$proofs"', 'admissions >"$proofs" --absent', 'invalid deploy-ec2'),
        ('docs/ec2.md', ' --invocation ID`', '`', 'invalid deploy-ec2'),
        ('docs/ec2.md', '| `resume-prepare` |', '| `verify` |', 'EC2 retry table'),
        ('docs/testing.md', '`grouped-patroni` | 28', 'grouped-patroni | 20', 'guest memory'),
        ('docs/testing.md', '| Selection | GiB | Failure', '| Selection | memory | Failure', 'guest memory'),
        ('docs/ec2.md', 'fleet checkpoint\n', 'fleet checkpoint && fleet absent\n', 'invalid deploy-ec2 arguments'),
        ('docs/ec2.md', 'fleet checkpoint\n', 'fleet checkpoint || fleet absent\n', 'invalid deploy-ec2 arguments'),
        (eks, '| `replan-lost`', '| `replan-absent`', 'EKS recovery table'),
        (eks, '--vanished-pod-uid "<VANISHED_POD_UID>" ', '', 'invalid deploy-eks-fleet arguments'),
        ('docs/ec2.md', 'fleet install NAME', 'fleet install', 'invalid deploy-ec2 arguments'),
        (eks, '--lane a ', '--lane neither ', 'invalid deploy-eks-fleet arguments'),
        (eks, 'all cold at idle', 'all warm at idle', 'EKS idle capacity'),
        ('examples/nixos-ha/README.md', 'two independent workers', 'six independent workers', 'NixOS workers'),
        (eks, 'PostgreSQL 18', 'PostgreSQL 19', 'expected RDS PostgreSQL'),
        (managed, 'keeps one worker', 'keeps five workers', 'stale warm_workers claim'),
    ]:
        reject(page, pages[page].replace(before, after, 1), expected)


if __name__ == '__main__':
    compare.check_plan()
    # Both ledgers are historical: verify the frozen links, not retired commands.
    list(links('PLAN.md', Path('PLAN.md').read_text(), {}))
    targets = json.loads(sys.argv[1])
    pages = {str(p): p.read_text() for p in sorted(Path('.').rglob('*.md'))}
    audit(pages, targets)
    controls(pages, targets)
    print(f'Checked {len(pages.keys() - HISTORICAL)} active guides, frozen records, links, commands, defaults and negative controls')
