"""Site expectations from synthetic bootstrap replies, never a renderer or saved record."""
from hashlib import sha256
import json


DNS = '.hydra-fleet.svc.cluster.local'
SERVICE = '/run/hydra/postgres/pg_service.conf'
AUTH = {lane: 'hydra-journal-v1:' + lane * 64 for lane in 'ab'}
ARGS = ['--impure', '--workers', '1', '--force-recurse', '--eval-store', 'daemon', '--max-memory-size', '0']
SOURCES = {lane: {'source': f'/run/hydra-fleet/sources/{lane}.nix', 'evaluationArgs': ARGS} for lane in 'ab'}
SLOTS = [('worker-a', '19'), ('worker-b', '20')]
CLAIMANTS = [claimant for _, claimant in SLOTS]
LIMITS = [{'name': name, 'maximum': 1} for name, _ in SLOTS]
SELECTION = {'name': ['ci', 'job'], 'output': 'out'}
GROUP = {'scope': 'b' * 64, 'wireHistory': 'a' * 32}
# Fixed identities from the original independent examples, not a second
# implementation of the platform's installation fingerprint algorithm.
IDENTITY = {False: 'b5695f74460e32511848e5f5414f6a3d92165edace6f0549719b5cd9b0decbd0',
            True: 'd02960973aa664f529a718b7d4190c38adb2e30d173bf15f6589efafa8a234b4'}
POLICY = {'repair': True, 'autoSelect': True, 'autoSettle': False}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def pg(service):
    return {'service': service, 'serviceFile': SERVICE}


def evaluator(slot):
    return {'psql': '/bin/psql', 'iets': '/bin/iets',
            'postgresJournal': dict(pg('journal_' + slot), epoch=0),
            'profiles': [dict(SOURCES[lane], key='lane-' + lane) for lane in 'ab']}


def expected(shared, boot):
    """The small, fixed a/b scenario in EKS coordinates, including command payloads."""
    primary = 'aa' if shared else 'ab'
    successors = 'bb' if shared else 'ba'
    setup, roster, lanes, members = [], {}, [], []
    schedule = {'admissionBatch': 4, 'realizationBatch': 8, 'interval': 1000,
                'routes': [{'host': name + DNS, 'claimant': claimant, 'port': 20070, 'timeoutMs': 30000}
                           for name, claimant in SLOTS]}
    mode = {'groupedManaged': True, 'reserveWhileCold': True}
    destination = boot['receipt_a']['managedWarmQueue']['destination']
    group = GROUP | {k: v for k, v in destination.items() if k not in ('registry', 'ledger')}
    files = {}
    for i, lane in enumerate('ab'):
        source, ledger = pg('source_' + lane), pg('ledger_' + lane)
        job = {'project': 'demo', 'jobset': lane}
        endpoint = {'host': 'eval-' + primary[i] + DNS, 'port': 20060}
        successor = {'host': 'eval-' + successors[i] + DNS, 'port': 20060,
                     'authority': AUTH[successors[i]], 'maxConcurrent': 2}
        # Use the original A/B observations, not the installer's interpretation
        # of them. B must attach to exactly the group acquired by A.
        receipt = boot['receipt_' + lane]
        queue = receipt['managedWarmQueue']
        evaluation = queue['evaluator']
        attach = {'existingManaged': group} if i else {'realizationResourceLimits': LIMITS}
        setup.append(['setup-' + lane, {
            **job, **endpoint, **mode, **attach, 'scalerElection': True,
            'source': source, 'ledger': ledger, 'managed': pg('managed'),
            'evaluationPlacement': queue['evaluationPlacement'], 'rule': queue['rule'],
            'invocationRange': evaluation['invocationRange'], 'evaluationResourceLimits': evaluation['resourceLimits']}])
        lanes.append(dict(job, managedWarmQueue=queue))
        members.append({**mode, **job, 'managedSuccessor': successor, 'remote': {
            'managedWarmQueue': queue, 'profiles': [dict(job, profile='lane-' + lane)],
            'evaluator': dict(endpoint, authority=AUTH[primary[i]], iets='/bin/iets'),
            'registry': {'backend': 'postgres', 'executable': '/bin/psql', 'postgres': source}}})
        full = dict(receipt, managedSuccessor=successor, trustDirectSuccess=True, managedSuccessorPolicy=POLICY)
        roster[lane] = full
        files[f'lane-{lane}-schedule.json'] = {**receipt, **schedule}
        files[f'reconcile-{lane}.json'] = full
    files['gateway.json'] = {
        'jobsets': [dict(SOURCES[l], project='demo', name=l, selections=[SELECTION]) for l in 'ab'],
        'remote': {'readinessBudgetMs': 1000, 'managedWarmQueues': members}}
    files['shared-schedule.json'] = {
        **mode, **schedule, 'lanes': lanes,
        'remotePlanner': {'host': 'highs' + DNS, 'port': 50080, 'timeoutMs': 10000}}
    return files, setup + [['install-rosters', roster]]


# Enumerate the allowed adapter differences, rather than stripping every
# host, file, or cold-reservation field before comparing the two platforms.
EC2 = {SERVICE: '/run/hydra-fleet/pg.conf', 'highs' + DNS: 'localhost',
       'eval-a' + DNS: 'evaluator1', 'eval-b' + DNS: 'evaluator2',
       'worker-a' + DNS: 'worker1', 'worker-b' + DNS: 'worker2',
       '/execution': '/var/lib/execution', '/run/hydra-cache/signing-key': '/run/hydra-fleet/signing',
       'http://staging-cache' + DNS + ':8081': 'http://127.0.0.1:18081'}


def as_ec2(value):
    if isinstance(value, list):
        return [as_ec2(item) for item in value]
    if not isinstance(value, dict):
        return EC2.get(value, value)
    result = {k: as_ec2(v) for k, v in value.items()}
    if 'reserveWhileCold' in result:
        if 'managedWarmQueue' in result:  # Hydra omits false in a receipt
            del result['reserveWhileCold']
        else:
            result['reserveWhileCold'] = False
    return result
