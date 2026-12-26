"""Public inventory, exported command checks and isolated mocked provider plans."""
import json
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

import compare
from evidence import PUBLIC_GUESTS, ROOTS, check_plans
from local import build, capacity, digest, evaluate, output

ADDED = {'architecture', 'documentation', 'bootstrap-contract', 'fleet-contracts', 'fixture-bridge'}
APPS = {'deploy-ec2', 'deploy-eks-fleet', 'upgrade-history', 'check-ec2-termination', 'test-terraform'}


def inventory(before, current, scenarios):
    """An alias must share the same derivation AND output, not just have a familiar name."""
    compare.compare(before, current)
    if len(current['fixed']) + len(current['managed']) != 9 or set(current['programs']) != APPS:
        raise ValueError('unexpected systems or apps')
    for kind, systems in current['interface']['targets'].items():
        for system, names in systems.items():
            expected = set(before['interface']['targets'][kind][system])
            if (kind, system) == ('checks', 'x86_64-linux'):
                expected.update(ADDED)
            if set(names) != expected or len(names) != len(expected):
                raise ValueError(f'unreviewed {kind} on {system}')
            if system == 'x86_64-linux' and kind != 'devShells' and expected != current[kind].keys():
                raise ValueError(f'incomplete {kind} inventory')
    checks, packages = current['checks'], current['packages']
    aliases = {name for name, case in scenarios.items() if case.get('alias')}
    if checks.keys() & packages.keys() != aliases or len(aliases) != 13:
        raise ValueError('wrong aliases')
    for name, case in scenarios.items():
        if name not in current[case['target']] or (case['driver'] != 'postgres') != (name in PUBLIC_GUESTS):
            raise ValueError(f'wrong target for {name}')
        if name in aliases and checks[name] != packages[name]:
            raise ValueError(f'divergent alias: {name}')
    targets = checks | packages
    if not PUBLIC_GUESTS.keys() <= targets.keys() or len(scenarios) != 69:
        raise ValueError('incomplete guest or fixture coverage')
    if len(targets) != 99 or any(len({t[k] for t in targets.values()}) != len(targets) for k in ('drv', 'out')):
        raise ValueError('missing or duplicate public outputs')
    return targets


def capture(directory):
    compare.check_fixture(os.environ['EXAMPLES_REF'])
    for name, ref in [('before', 'git+' + Path.cwd().as_uri() + '?rev=' + compare.BASE),
                      ('current', os.environ['EXAMPLES_REF'])]:
        capacity()
        data = evaluate('--expr', 'import ./tests/baseline/outputs.nix (builtins.getFlake (builtins.getEnv "REF"))',
                        REF=ref)
        (directory / (name + '.json')).write_text(json.dumps(data, indent=2))
    selected = targets(directory)
    print(f'{len(selected)} public outputs including {len(PUBLIC_GUESTS)} guests; not build evidence')
    return {'status': 'compared'}


def targets(directory):
    before, current, scenarios = (json.loads(p.read_text()) for p in (
        directory / 'before.json', directory / 'current.json', Path('tests/fleet/scenarios.json')))
    return inventory(before, current, scenarios)


def app_target(name):
    # Extract the actual exported program, not a second build of the package definition.
    app = evaluate('--expr', '''let f = builtins.getFlake (builtins.getEnv "EXAMPLES_REF");
      program = f.apps.x86_64-linux.${builtins.getEnv "APP"}.program;
      in { inherit program; inputs = builtins.attrNames (builtins.getContext program); }''', APP=name)
    [drv] = app['inputs']
    program = app['program']
    path = output('nix-store', '-q', '--outputs', drv)
    if not drv.endswith('.drv') or not program.startswith(path + '/bin/'):
        raise ValueError(f'not an application output: {name}')
    return program, {'drv': drv, 'out': path}


def application(directory, program, target, mirror, providers):
    result = build(directory, target)
    with tempfile.TemporaryDirectory() as tmp:
        if providers:
            run_plans(directory, program, Path(tmp), mirror, providers)
        else:
            call = subprocess.run([program], check=False, cwd=tmp, capture_output=True, timeout=20)
            (directory / 'usage').write_bytes(call.stderr)
            if call.returncode != 2 or call.stdout or not call.stderr.lower().startswith(b'usage:'):
                raise ValueError(f'unexpected no-argument response from {program}')
    return result


def binaries(mirror):
    # Require an unpacked, operator-approved x86_64 Linux mirror, not a shared cache.
    base = mirror / 'registry.terraform.io/hashicorp'
    return {str(p.relative_to(mirror)): digest(p)
            for p in sorted(base.glob('*/*/linux_amd64/*-provider-*')) if p.is_file()}


def providers(mirror):
    packages = binaries(mirror)
    for name in ('aws', 'archive'):
        if not any(key.startswith(f'registry.terraform.io/hashicorp/{name}/') for key in packages):
            raise ValueError(f'missing unpacked {name} provider in {mirror}')
    return packages


def run_plans(directory, program, work, mirror, approved):
    # The source tree may contain ignored operator files. Never use or copy them.
    archive = work / 'source.tar'
    subprocess.run(['git', 'archive', 'HEAD', '-o', archive], check=True)
    with tarfile.open(archive) as source:
        source.extractall(work, filter='data')
    config = work / 'terraform.rc'
    config.write_text('provider_installation {\n  filesystem_mirror { path = ' + json.dumps(str(mirror)) + ' }\n}\n')
    env = os.environ | {'TF_CLI_CONFIG_FILE': str(config), 'TF_PLUGIN_CACHE_DIR': str(work / 'cache'),
                        'CHECKPOINT_DISABLE': '1', 'TF_IN_AUTOMATION': 'true'}
    capacity()
    log = directory / 'plans.log'
    with log.open('w') as stream:
        subprocess.run([program], cwd=work, env=env, stdout=stream, stderr=subprocess.STDOUT, check=True)
    check_plans(log.read_text())
    verify_providers(directory, work, approved)


def verify_providers(directory, work, approved):
    for root in ROOTS:
        installed = binaries(work / root / '.terraform/providers')
        names = ['aws', 'archive'] if root == 'examples/managed-ec2' else ['aws']
        if (sorted(key.split('/')[2] for key in installed) != sorted(names)
                or any(approved.get(k) != v for k, v in installed.items())):
            raise ValueError(f'unexpected provider selection for {root}')
        (directory / (Path(root).name + '.providers')).write_text(json.dumps(installed, sort_keys=True))
