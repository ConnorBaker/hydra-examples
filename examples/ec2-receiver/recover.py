"""Check both grouped canary outputs with the pinned, read-only Hydra issuer."""
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

import runner
from runner import (
    DEMO_RANGES,
    canary_triggers,
    check_job,
    check_workload,
    confirmed_reference,
    require,
    same,
    unique_fields,
)

WORK = Path('/var/lib/hydra-ec2-receiver')
RUNTIME = Path('/run/hydra-fleet')
# RFC 8032 §7.1 test 1 public key. Keep the actual signer *name*, not its bytes.
OTHER_KEY = '11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo='


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_fields)


def wrong_key(key):
    match = isinstance(key, str) and re.fullmatch(r'([A-Za-z0-9_.-]+):([A-Za-z0-9+/]{43}=)', key)
    require(match and match[2] != OTHER_KEY, 'expected a distinct trusted artifact public key')
    return f'{match[1]}:{OTHER_KEY}'


def check_inputs(bundle):
    plan = read(bundle / 'profiles.json')
    check_workload(plan)
    intent = read(bundle / 'canary.json')
    complete = read(bundle / 'canary-complete.json')
    require(isinstance(complete, dict), 'invalid canary result')
    handles = {lane: read(bundle / f'canary-{lane}.json') for lane in 'ab'}
    canary_triggers(intent, handles, complete)
    wire, profiles = intent['wireHistory'], plan['profiles']
    require(set(profiles) == {'a', 'b'}, 'expected both canary profiles')
    primary = profiles['a']
    wrong_key(primary.get('trustedPublicKey'))  # validate before preparing either registry
    if 'provider' in plan:
        provider, cache = plan['provider'], plan['cache']
        require(provider in ('azure', 'gcp') and cache['provider'] == provider
                and cache['reader'] and cache['reader'] != cache['writer'], 'expected dedicated cache reader')
        receiver = f"{provider}-canary-{plan['instanceId']}"
        route = {'cache': 'http://127.0.0.1:18082/cache'}
    else:
        receiver = 'ec2-canary-receiver'
        require(set(primary['privateS3Cache']) == {'bucket', 'region'}, 'unexpected S3 selector')
        route = {'privateS3Cache': primary['privateS3Cache']}
    for lane, profile in profiles.items():
        queue = profile['managedWarmQueue']
        check_job(lane, queue)
        require(profile['project'] == runner.PROJECT and profile['jobset'] == lane and profile['groupedManaged'] is True
                and queue['wireHistory'] == wire and re.fullmatch('[0-9a-f]{64}', queue['scope'])
                and all(queue[k] == primary['managedWarmQueue'][k] for k in ('scope', 'destination'))
                and profile['directory'] == str(WORK / lane) and profile['receiver'] == receiver
                and {k: profile[k] for k in ('cache', 'privateS3Cache') if k in profile} == route
                and profile['trustedPublicKey'] == primary['trustedPublicKey'], f'{lane}: foreign profile')
        for role, registry, ledger in [('destination', 'managed', 'managed'),
                                       ('evaluator', 'source_' + lane, 'ledger_' + lane)]:
            for target, service in [('registry', registry), ('ledger', ledger)]:
                require(queue[role][target] == {'service': service, 'serviceFile': str(RUNTIME / 'pg.conf')},
                        f'{lane}: unexpected database target')
        expected = {'owner': DEMO_RANGES[lane]['authority'], 'ranges': list(DEMO_RANGES.values())}
        require(same(queue['evaluator'].get('invocationRange'), expected), f'{lane}: unexpected invocation range')
    return plan, complete


def absent(path):
    # A broken link or an inaccessible store is not evidence of absence.
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise ValueError(f'expected a fresh receiver: {path} already exists')


def check_instance(plan):
    if 'provider' not in plan:
        instance = Path('/sys/class/dmi/id/board_asset_tag').read_text().strip()
        require(re.fullmatch('i-[0-9a-f]{17}', instance) and instance == plan['instanceId'], 'wrong EC2 instance')
        return
    if plan['provider'] == 'azure':
        route, headers = '/metadata/instance/{}?api-version=2025-04-07&format=text', {'Metadata': 'true'}
        paths = ('compute/vmId', 'compute/subscriptionId', 'network/interface/0/ipv4/ipAddress/0/privateIpAddress')
    else:
        require(plan['provider'] == 'gcp', 'unknown provider')
        route, headers = '/computeMetadata/v1/{}', {'Metadata-Flavor': 'Google'}
        paths = ('instance/id', 'project/project-id', 'instance/network-interfaces/0/ip')
    # Fixed non-secret leaves only. HTTPConnection uses neither proxies nor redirects.
    for field, path in zip(('instanceId', 'account', 'receiver_ipv4'), paths, strict=True):
        with closing(HTTPConnection('169.254.169.254', timeout=3)) as conn:
            conn.request('GET', route.format(path), headers=headers)
            with conn.getresponse() as response:
                require(response.status == 200, 'invalid metadata response')
                if plan['provider'] == 'gcp':
                    require(response.getheader('Metadata-Flavor') == 'Google', 'not Google metadata')
                value = response.read(256).decode('ascii')
                require(0 < len(value) < 256 and value.rstrip('\r\n').lower() == plan[field], f'wrong receiver {field}')


def prepare(plan):
    check_instance(plan)
    absent(Path('/var/lib/hydra-fleet-install'))
    runtime = RUNTIME.lstat()
    require(stat.S_ISDIR(runtime.st_mode) and runtime.st_uid == os.geteuid() and not runtime.st_mode & 0o077
            and {p.name for p in RUNTIME.iterdir()} == {'ca.pem', 'pgpass'}, 'expected only private receiver inputs')
    for p in RUNTIME.iterdir():
        st = p.lstat()
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and not st.st_mode & 0o077,
                'expected private regular files')
    writer = plan['writer']
    require(re.fullmatch('[A-Za-z0-9.-]+', writer), 'invalid writer name')
    WORK.mkdir(mode=0o700)  # never reuse a registry, even after a partial run
    with (RUNTIME / 'pg.conf').open('x') as out:
        for db in ('source_a', 'ledger_a', 'source_b', 'ledger_b', 'managed'):
            out.write(f'[{db}]\nhost={writer}\nport=5432\ndbname={db}\nuser=hydra_receiver\n'
                      f'passfile={RUNTIME}/pgpass\nsslmode=verify-full\nsslrootcert={RUNTIME}/ca.pem\n'
                      'target_session_attrs=primary\noptions=-c default_transaction_read_only=on\n'
                      'connect_timeout=10\n\n')


def issue(profile, run, *, reject=False):
    config = WORK / 'profile.json'
    config.write_text(json.dumps(profile))
    result = subprocess.run(
        ['hydra-managed-warm-issuer-postgres', '--recover-published-from-cache', str(config), run['triggerId']],
        env={'HOME': str(WORK), 'PATH': os.environ['PATH'], 'AWS_EC2_METADATA_V1_DISABLED': 'true',
             'NIX_CONFIG': 'experimental-features = nix-command\nsubstituters =\nrequire-sigs = true'},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=180)
    if reject:
        reason = f"path '{run['path']}' is untrusted"
        require(result.returncode > 0 and not result.stdout.strip() and reason in result.stderr
                and '"confirmed"' not in result.stderr and '"skipped"' not in result.stderr,
                'expected explicit signature rejection of the selected path')
        return {'exit': result.returncode, 'reason': reason}
    require(result.returncode == 0, f"issuer failed for {run['triggerId']} (exit {result.returncode})")
    # Unlike kubectl attach, a direct issuer has exactly one JSON result.
    return json.loads(result.stdout, object_pairs_hook=unique_fields)


def recover_lane(profile, run):
    lane, path = profile['jobset'], Path(run['path'])
    require(runner.store_name(run['path']) == runner.output_name(lane), f'{lane}: wrong canary path')
    wrong = profile | {'trustedPublicKey': wrong_key(profile['trustedPublicKey'])}
    (WORK / lane).mkdir(mode=0o700)

    def retained():
        if runner.WORKLOAD is None:
            require(not path.is_symlink() and path.is_file() and path.stat().st_size == 2
                    and path.read_bytes() == f'{lane}\n'.encode(), f'{lane}: wrong local demo output')
            return
        # Re-hash the actual tree, not the Nix database or the signed narinfo.
        require(path.exists(), f'{lane}: missing recovered output')
        result = subprocess.run(
            ['nix', '--extra-experimental-features', 'nix-command', 'hash', 'path', '--type', 'sha256', str(path)],
            env={'HOME': str(WORK), 'PATH': os.environ['PATH']}, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False, timeout=180)
        require(result.returncode == 0 and result.stdout.removesuffix('\n') == first['narHash'],
                f'{lane}: different recovered NAR')

    absent(path)
    cold = issue(wrong, run, reject=True)
    absent(path)
    first = issue(profile, run)
    ref = confirmed_reference(first, history=profile['managedWarmQueue']['wireHistory'],
                              directory=profile['directory'], destination=profile['receiver'])
    # The canary settles generation zero; a later assignment can still win.
    request, generation = ref['key'].split('-')[2:4]
    require(first['path'] == run['path'] and generation == '0', f'{lane}: wrong recovered output or generation')
    retained()
    warm = issue(wrong, run, reject=True)
    retained()
    again = issue(profile, run)
    require(same(again, first | {'status': 'skipped'}), f'{lane}: changed retained receipt')
    retained()
    return request, {'rejectedKey': wrong['trustedPublicKey'], 'coldRejection': cold, 'receipt': first,
                     'retainedRejection': warm, 'replay': again}


def recover(bundle):
    plan, complete = check_inputs(bundle)
    for run in complete['runs'].values():
        absent(Path(run['path']))
    prepare(plan)
    # Both lanes share a realization allocator independent of the parent runs.
    requests, evidence = {}, {}
    for lane in 'ab':
        requests[lane], evidence[lane] = recover_lane(plan['profiles'][lane], complete['runs'][lane])
    require(requests['a'] != requests['b'], 'duplicate published request ID')
    identity = {k: plan[k] for k in ('provider', 'account', 'receiver_ipv4', 'instanceId', 'cache') if k in plan}
    return identity | {'canary': complete, 'recovery': evidence}


if __name__ == '__main__':
    if len(sys.argv) != 2 or os.geteuid() != 0:
        raise SystemExit('usage (as root on the receiver): recover.py BUNDLE_DIRECTORY')
    os.umask(0o077)
    print(json.dumps(recover(Path(sys.argv[1]))))
