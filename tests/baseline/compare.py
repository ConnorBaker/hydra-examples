"""Check the grouped deployment contracts against the frozen profiles."""
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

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
        sys.exit('usage: python3 -B tests/baseline/compare.py')
    print(json.dumps(check_fixture('git+' + Path.cwd().as_uri(), locked_pin()), indent=2, sort_keys=True))
