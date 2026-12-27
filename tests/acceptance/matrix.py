"""Build inventory, exported command checks and isolated mocked provider plans."""
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import compare
from cases import PROBES, SHARED_EVALUATION
from evidence import INVENTORY_GUESTS, PRIVATE_GUESTS, ROOTS, check_plans
from local import build, capacity, digest, evaluate, output, registered

APPS = {'deploy-ec2', 'deploy-eks-fleet', 'check-ec2-termination', 'test-terraform'}
SYSTEMS = {'x86_64-linux', 'aarch64-linux', 'aarch64-darwin'}
HOST = 'x86_64-linux'


# Registry entries already identify each workload and its execution driver.
# Classify every remaining output explicitly; a new VM is never a generic build.
PORTABLE = {
    'apps-shellcheck', 'capacity-election', 'distributed-ec2', 'ec2-lifecycle', 'ec2-receiver',
    'ec2-termination', 'lambda-trigger', 'nix-lint', 'static-checkpoints', 'static-operator',
    'terraform-lint', 'treefmt',
}
HOST_ONLY = {
    'architecture', 'bootstrap-contract', 'descriptor-wire', 'documentation', 'ec2-actuator',
    'eks-fleet-config', 'eks-fleet-credentials', 'fixture-bridge', 'fleet-contracts',
    'grouped-patroni', 'input-staging', 'listener-retirement', 'replay-guard',
}
PRODUCTS = {'eks-fleet-image', 'eks-fleet-worker-image'}
LIBRARY = {'mkStaticEc2', 'mkEc2Receiver', 'eksFleet'}
ROUTE_BOUND = {'setupAConfig', 'setupBConfig', 'fleetConfigs', 'scalerConfig'}
ROUTE_ARGS = {'serviceFile', 'evalHostA', 'evalHostB', 'port', 'evalHosts', 'evalPorts',
              'workerHosts', 'workerPorts', 'plannerHost', 'plannerPort'}


def host_targets(scenarios):
    """Do not let an unclassified target skip memory admission and guest log checks."""
    checks = PORTABLE | HOST_ONLY
    opt_in = {'postgres-linkage'}
    reserved = checks | PRODUCTS | opt_in | APPS | PRIVATE_GUESTS.keys() | PROBES.keys()
    for name, case in scenarios.items():
        if name in reserved:
            raise ValueError(f'overlapping target: {name}')
        if (not isinstance(case, dict) or case.keys() != {'driver', 'options', 'target'}
                or not isinstance(case['options'], dict)):
            raise ValueError(f'wrong scenario fields for {name}')
        driver = 'postgres'
        if name in INVENTORY_GUESTS:
            driver = 'k3s' if name.startswith('eks-') else 'systemd'
        if case['driver'] != driver or not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9._+-]*', name):
            raise ValueError(f'wrong driver or unsafe name for {name}')
        if case['target'] not in ('checks', 'optIn'):
            raise ValueError(f'wrong target for {name}')
        group = checks if case['target'] == 'checks' else opt_in
        group.add(name)
    # This case requires ordered replay and saturation evidence by name.
    if (SHARED_EVALUATION not in checks
            or scenarios[SHARED_EVALUATION]['options'].get('sharedEvaluation') is not True):
        raise ValueError(f'missing or disabled default check: {SHARED_EVALUATION}')
    if (checks & INVENTORY_GUESTS.keys() != {'grouped-patroni', 'systemd-fleet', 'eks-fleet-k3s'}
            or not INVENTORY_GUESTS.keys() <= checks | opt_in):
        raise ValueError('wrong default or opt-in guest coverage')
    if len(checks) != 49 or len(opt_in) != 26:
        raise ValueError('expected 49 checks and 26 opt-in tests')
    return {'checks': checks, 'packages': PRODUCTS, 'optIn': opt_in}


def inventory(current, scenarios, pin):
    """Check every advertised and opt-in ID before combining the disjoint workloads."""
    fields = {'hydra', 'interface', 'checks', 'packages', 'optIn', 'apps', 'devShells', 'formatter'}
    if current.keys() - {'contracts'} != fields:
        raise ValueError('unexpected inventory fields')
    if current['hydra'] != pin:
        raise ValueError('wrong Hydra pin in inventory')
    interface = current['interface']
    targets = interface['targets']
    if (set(targets) != {'apps', 'checks', 'packages', 'devShells'}
            or not targets.keys() <= set(interface['top']) or 'optIn' in interface['top']
            or set(current['formatter']) != SYSTEMS
            or interface['configurations'] or interface['library'].keys() != LIBRARY):
        raise ValueError('unexpected grouped interface')
    renderer = interface['renderer']
    if (not ({'pgSecretControl', 'installationFingerprint'} | ROUTE_BOUND) <= renderer.keys()
            or {'pgSecret', 'safetyFingerprint'} & renderer.keys()
            or any(not isinstance(renderer[name], dict) or ROUTE_ARGS & renderer[name].keys()
                   for name in ROUTE_BOUND)):
        raise ValueError('unexpected renderer interface')
    for kind, advertised in targets.items():
        if set(current[kind]) != SYSTEMS or advertised != {s: sorted(current[kind][s]) for s in SYSTEMS}:
            raise ValueError(f'incomplete {kind} inventory')
    host = host_targets(scenarios)
    ids = list(current['formatter'].values())
    for system in sorted(SYSTEMS):
        wanted = host if system == HOST else {'checks': PORTABLE, 'packages': set()}
        for kind, names in (wanted | {'apps': APPS, 'devShells': {'default'}}).items():
            actual = current[kind] if kind == 'optIn' else current[kind][system]
            if not isinstance(actual, dict):
                raise ValueError(f'missing or invalid {system} {kind}')
            if names != actual.keys():
                raise ValueError(f'unclassified or missing {system} {kind}: {sorted(names ^ actual.keys())}')
            if kind != 'apps':
                ids.extend(actual.values())
                continue
            for name, app in actual.items():
                program, target = app_target(name, app, query=False)
                command = name if name == 'check-ec2-termination' else 'hydra-' + name
                if app['type'] != 'app' or program != target['out'] + '/bin/' + command:
                    raise ValueError(f'wrong program for {name} on {system}')
                ids.append(target)
    distinct_targets(ids)
    return current['checks'][HOST] | current['packages'][HOST] | current['optIn']


def distinct_targets(ids):
    """Never let a different drill reuse the same derivation or output."""
    seen = set()
    for entry in ids:
        if not isinstance(entry, dict) or entry.keys() != {'drv', 'out'}:
            raise ValueError('invalid target fields')
        for field, path in entry.items():
            if (not isinstance(path, str) or not re.fullmatch(r'/nix/store/[0-9a-z]{32}-[^/\s]+', path)
                    or path.endswith('.drv') != (field == 'drv') or path in seen):
                raise ValueError(f'invalid or duplicate {field}: {path!r}')
            seen.add(path)


def read_scenarios():
    return json.loads((Path(__file__).resolve().parents[1] / 'fleet/scenarios.json').read_text())


def capture(directory, pin):
    scenarios = read_scenarios()
    # Two independent evaluations of the same immutable source, never an old
    # deployment. The receipt also compares both file digests on reuse.
    for name in ('current', 'repeat'):
        capacity()
        data = evaluate('--expr', '''let repo = builtins.getFlake (builtins.getEnv "EXAMPLES_REF");
          in import (repo.outPath + "/tests/baseline/outputs.nix") repo''')
        selected = inventory(data, scenarios, pin)
        capacity()
        data['contracts'] = compare.check_fixture(os.environ['EXAMPLES_REF'], pin)
        (directory / (name + '.json')).write_text(json.dumps(data, indent=2, sort_keys=True) + '\n')
    print(f'{len(selected)} distinct {HOST} checks, products and opt-in tests; evaluated only. '
          'Full EC2 systems require plans.')
    return {'status': 'compared'}


def app_target(name, app, *, query=True):
    """Inventory is evaluation-only. Check the selected output again before dispatch."""
    [drv] = app['inputs']
    program = app['program']
    path, sep, _ = program.partition('/bin/')
    if not sep or not isinstance(drv, str) or not drv.endswith('.drv'):
        raise ValueError(f'invalid application target: {name}')
    if query and output('nix-store', '-q', '--outputs', drv) != path:
        raise ValueError(f'not an application output: {name}')
    return program, {'drv': drv, 'out': path}


def application(directory, job):
    result = build(directory, job['target'])
    registered(job['target'])  # Check before execution as well as at receipt time.
    with tempfile.TemporaryDirectory() as tmp:
        if job['phase'] == 'plans':
            run_plans(directory, Path(tmp), job)
        else:
            program = job['program']
            call = subprocess.run([program], cwd=tmp, capture_output=True, timeout=20)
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
    missing = {'aws', 'archive'} - {key.split('/')[2] for key in packages}
    if missing:
        raise ValueError(f'missing unpacked providers in {mirror}: {sorted(missing)}')
    return packages


def run_plans(directory, work, job):
    # The source tree may contain ignored operator files. Never use or copy them.
    archive = work / 'source.tar'
    subprocess.run(['git', 'archive', job['examples'], '-o', archive], check=True)
    shutil.unpack_archive(archive, work, filter='data')
    config = work / 'terraform.rc'
    path = json.dumps(job['mirror'])
    config.write_text('provider_installation {\n  filesystem_mirror { path = ' + path + ' }\n}\n')
    env = os.environ | {'TF_CLI_CONFIG_FILE': str(config), 'TF_PLUGIN_CACHE_DIR': str(work / 'cache'),
                        'CHECKPOINT_DISABLE': '1', 'TF_IN_AUTOMATION': 'true'}
    capacity()
    log = directory / 'plans.log'
    with log.open('w') as stream:
        subprocess.run([job['program']], cwd=work, env=env, stdout=stream, stderr=subprocess.STDOUT, check=True)
    check_plans(log.read_text(), work)
    verify_providers(directory, work, job['providers'])


def verify_providers(directory, work, approved):
    for root in ROOTS:
        names = ['archive', 'aws'] if root == 'examples/managed-ec2' else ['aws']
        installed = binaries(work / root / '.terraform/providers')
        if sorted(key.split('/')[2] for key in installed) != names or not installed.items() <= approved.items():
            raise ValueError(f'unexpected provider selection for {root}')
        (directory / (Path(root).name + '.providers')).write_text(json.dumps(installed, sort_keys=True))
