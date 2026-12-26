"""Compare serialized deployment contracts with the frozen pre-refactor capture.

Run from the repository root. The inexpensive default rerenders fixtures; the
optional two arguments are `outputs.nix` captures (baseline first). Derivation
changes are reported for individual review, not silently accepted as parity.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys


BASE = 'a1859a791e242a97aaa49de66d4771616bdbebed'
PLAN = 'a868c4f1ecc5e1eeee29e6f31da1018daac9a33d8fb69959092c12a2a4ad6271'
CARDS = [f'{c}{i}' for c, start, stop in [('A', 0, 5), ('B', 1, 4), ('C', 0, 8), ('D', 1, 5)]
         for i in range(start, stop)]


def check_plan():
    if hashlib.sha256(Path('PLAN.md').read_bytes()).hexdigest() != PLAN:
        raise ValueError(f'plan drift from {BASE}')
    ledger = Path('WIP.md').read_text()
    if re.findall(r'^\| ([A-D]\d+) \|', ledger, re.M) != CARDS or PLAN not in ledger:
        raise ValueError('missing, duplicate or reordered assignment or missing plan digest')


def signatures(projection):
    return {name: hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            for name, value in projection.items() if name != 'renderer'}


def check_fixture():
    probe = """
      let repo = builtins.getFlake "git+file://${builtins.getEnv "PWD"}";
          base = import ./tests/baseline/projection.nix repo;
      in { inherit base; profiles = import ./tests/baseline/profiles.nix { inherit repo base; }; }
    """
    result = json.loads(subprocess.check_output([
        'nix', 'eval', '--offline', '--impure', '--no-write-lock-file', '--builders', '',
        '--max-jobs', '0', '--cores', '1', '--json', '--expr', probe]))
    current = result['base']
    if current['refused'] != [True, True]:
        raise ValueError('incompatible installation accepted')
    for fixture, data in [('projection', current), ('profiles', result['profiles'])]:
        actual = signatures(data)
        expected = json.loads(Path(__file__).with_name(f'{fixture}.json').read_text())
        if actual != expected:
            changed = sorted(k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k))
            raise ValueError(f'changed {fixture}: {changed}')
    print('Unchanged: legacy, paired, refused, resources, shared and ten profiles · inspect renderer path separately:',
          current['renderer'])


def compare(before, after):
    for k in ('fixed', 'managed'):
        if before[k] != after[k]:
            raise ValueError(f'changed {k} systems')
    old, new = before['interface'], after['interface']
    if old.keys() != new.keys():
        raise ValueError('interface shape changed')
    for key in old.keys() - {'targets'}:
        if old[key] != new[key]:
            raise ValueError(f'changed interface: {key}')
    if {k: set(v) for k, v in old["targets"].items()} != {k: set(v) for k, v in new["targets"].items()}:
        raise ValueError("target kinds or systems changed")
    for kind, systems in old['targets'].items():
        for system, names in systems.items():
            now = set(new['targets'][kind][system])
            if lost := set(names) - now:
                raise ValueError(f'missing {kind} on {system}: {sorted(lost)}')
            if added := now - set(names):
                print(f'new {kind} on {system}: {sorted(added)}')
    for k in ('checks', 'packages', 'programs'):
        for name, prev in before[k].items():
            if prev != after[k][name]:
                print('review', k, name)


if __name__ == '__main__':
    if len(sys.argv) not in (1, 3):
        sys.exit('usage: compare.py [before.json after.json]')
    check_plan()
    check_fixture()
    if len(sys.argv) == 3:
        compare(*(json.loads(Path(arg).read_text()) for arg in sys.argv[1:]))
