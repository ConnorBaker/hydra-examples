"""Check the frozen plan and current grouped contracts, without an older checkout."""
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

PLAN = 'a868c4f1ecc5e1eeee29e6f31da1018daac9a33d8fb69959092c12a2a4ad6271'
CARDS = [f'{c}{i}' for c, start, stop in [('A', 0, 5), ('B', 1, 4), ('C', 0, 8), ('D', 1, 5)]
         for i in range(start, stop)]


def check_plan():
    if hashlib.sha256(Path('PLAN.md').read_bytes()).hexdigest() != PLAN:
        raise ValueError('plan drift')
    ledger = Path('WIP.md').read_text()
    if re.findall(r'^\| ([A-D]\d+) \|', ledger, re.MULTILINE) != CARDS or PLAN not in ledger:
        raise ValueError('missing, duplicate or reordered assignment or missing plan digest')


def signatures(projection):
    return {name: hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            for name, value in projection.items() if name != 'renderer'}


def locked_pin():
    lock = json.loads(Path('flake.lock').read_text())
    nodes = lock['nodes']
    inputs = nodes[lock['root']]['inputs']
    key = inputs['hydra']
    locked = nodes[key]['locked']
    expected = {'owner': 'ConnorBaker', 'repo': 'hydra', 'type': 'github', 'rev': locked['rev']}
    if (nodes[key]['original'] != expected or not expected.items() <= locked.items()
            or not re.fullmatch('[0-9a-f]{40}', locked['rev'])
            or not re.fullmatch('sha256-[A-Za-z0-9+/]{43}=', locked['narHash'])
            or any(k.startswith('hydra-') for k in inputs)
            or any(k != key and n.get('locked', {}).get('repo') == 'hydra' for k, n in nodes.items())):
        raise ValueError('expected one explicit, locked Hydra revision')
    return {'rev': locked['rev'], 'narHash': locked['narHash']}


def check_fixture(ref, pin):
    probe = """
      let repo = builtins.getFlake (builtins.getEnv "EXAMPLES_REF");
          fixture = name: import (repo.outPath + "/tests/baseline/${name}.nix");
          base = fixture "projection" repo;
      in {
        hydra = { inherit (repo.inputs.hydra) rev narHash; };
        projection = base;
        profiles = fixture "profiles" { inherit repo base; };
      }
    """
    result = json.loads(subprocess.check_output([
        'nix', 'eval', '--offline', '--impure', '--no-update-lock-file', '--no-write-lock-file', '--builders', '',
        '--max-jobs', '0', '--cores', '1', '--json', '--expr', probe], env=os.environ | {'EXAMPLES_REF': ref}))
    if result['hydra'] != pin:
        raise ValueError('wrong Hydra pin in grouped projections')
    if result['projection']['refused'] != [True, True]:
        raise ValueError('incompatible installation accepted')
    evidence = {'renderer': result['projection']['renderer']}
    for fixture in ('projection', 'profiles'):
        actual = signatures(result[fixture])
        expected = json.loads(Path(__file__).with_name(f'{fixture}.json').read_text())
        if actual != expected:
            changed = sorted(k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k))
            raise ValueError(f'changed {fixture}: {changed}')
        evidence[fixture] = actual
    return evidence


if __name__ == '__main__':
    if len(sys.argv) != 1:
        sys.exit('use tests/acceptance/run.py inventory for the public output inventory')
    check_plan()
    print(json.dumps(check_fixture('git+' + Path.cwd().as_uri(), locked_pin()), indent=2, sort_keys=True))
