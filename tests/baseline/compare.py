"""Compare serialized deployment contracts with the frozen pre-refactor capture.

Run from the repository root. Use tests/acceptance/run.py inventory for the
two-revision comparison. Report derivation changes for individual review.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

BASE = 'a1859a791e242a97aaa49de66d4771616bdbebed'
PLAN = 'a868c4f1ecc5e1eeee29e6f31da1018daac9a33d8fb69959092c12a2a4ad6271'
CARDS = [f'{c}{i}' for c, start, stop in [('A', 0, 5), ('B', 1, 4), ('C', 0, 8), ('D', 1, 5)]
         for i in range(start, stop)]


def check_plan():
    if hashlib.sha256(Path('PLAN.md').read_bytes()).hexdigest() != PLAN:
        raise ValueError(f'plan drift from {BASE}')
    ledger = Path('WIP.md').read_text()
    if re.findall(r'^\| ([A-D]\d+) \|', ledger, re.MULTILINE) != CARDS or PLAN not in ledger:
        raise ValueError('missing, duplicate or reordered assignment or missing plan digest')


def signatures(projection):
    return {name: hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            for name, value in projection.items() if name != 'renderer'}


def check_fixture(ref):
    probe = """
      let repo = builtins.getFlake (builtins.getEnv "EXAMPLES_REF");
          fixture = name: import (repo.outPath + "/tests/baseline/${name}.nix");
          base = fixture "projection" repo;
      in { inherit base; profiles = fixture "profiles" { inherit repo base; }; }
    """
    result = json.loads(subprocess.check_output([
        'nix', 'eval', '--offline', '--impure', '--no-write-lock-file', '--builders', '',
        '--max-jobs', '0', '--cores', '1', '--json', '--expr', probe], env=os.environ | {'EXAMPLES_REF': ref}))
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
    # Exact A0 delta: five new checks, no positional routing or duplicate
    # EKS exports. Do not discard renderer signatures from the comparison.
    expected = deepcopy(before['interface'])
    checks = expected['targets']['checks']['x86_64-linux']
    checks.extend(['architecture', 'documentation', 'bootstrap-contract', 'fleet-contracts', 'fixture-bridge'])
    checks.sort()
    renderer = expected['renderer']
    del renderer['pgSecret'], renderer['safetyFingerprint']
    # Directly exporting the common function exposes its real argument names.
    renderer['evaluatorConfig'] = {'journalService': False, 'sources': False, 'authority': True,
                                   'epoch': True, 'iets': True, 'psql': True}
    for fn, args in {
        'setupAConfig': ['evalHostA', 'port'], 'setupBConfig': ['evalHostB', 'port'],
        'fleetConfigs': ['evalHosts', 'evalPorts', 'workerHosts', 'workerPorts', 'plannerHost', 'plannerPort'],
        'scalerConfig': [],
    }.items():
        for name in ['serviceFile', *args]:
            del renderer[fn][name]
    if expected != after['interface']:
        changed = [key for key in expected.keys() | after['interface'].keys()
                   if expected.get(key) != after['interface'].get(key)]
        raise ValueError(f'changed interface: {sorted(changed)}')
    for k in ('checks', 'packages', 'programs'):
        for name, prev in before[k].items():
            if name not in after[k]:
                raise ValueError(f'missing {k}: {name}')
            if prev != after[k][name]:
                print('review', k, name)


if __name__ == '__main__':
    if len(sys.argv) != 1:
        sys.exit('use tests/acceptance/run.py inventory to compare revisions')
    check_plan()
    check_fixture('git+' + Path.cwd().as_uri())
