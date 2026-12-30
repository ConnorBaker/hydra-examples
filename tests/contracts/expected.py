"""Expected wire inputs from frozen profiles and independent synthetic bootstrap replies."""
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
GROUP = {'scope': 'b' * 64, 'wireHistory': 'a' * 32}
# Fixed identities from the original independent examples, not a second
# implementation of the platform's installation fingerprint algorithm.
IDENTITY = {False: 'b5695f74460e32511848e5f5414f6a3d92165edace6f0549719b5cd9b0decbd0',
            True: 'd02960973aa664f529a718b7d4190c38adb2e30d173bf15f6589efafa8a234b4'}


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


def expected(reference, boot):
    # The hash-checked profiles already fix the gateway, schedules, successor
    # routes and policies. Substitute only the wire fixture's job inputs and
    # independently supplied queue bindings, never the installer's output.
    files = {name: json.loads(raw) for cm in reference if cm['kind'] == 'ConfigMap'
             and cm['metadata']['name'].rsplit('-', 1)[0] in ('gateway', 'coordinator')
             for name, raw in cm['data'].items()}
    gateway = files['gateway.json']
    actions, roster = [], {}
    destination = boot['receipt_a']['managedWarmQueue']['destination']
    group = GROUP | {k: v for k, v in destination.items() if k not in ('registry', 'ledger')}
    for i, lane in enumerate('ab'):
        queue = boot['receipt_' + lane]['managedWarmQueue']
        evaluation = queue['evaluator']
        gateway['jobsets'][i].update(SOURCES[lane])
        schedule = files[f'lane-{lane}-schedule.json']
        roster[lane] = files[f'reconcile-{lane}.json']
        for entry in (gateway['remote']['managedWarmQueues'][i]['remote'],
                      files['shared-schedule.json']['lanes'][i], schedule, roster[lane]):
            entry['managedWarmQueue'] = queue
        attach = {'existingManaged': group} if i else {'realizationResourceLimits': LIMITS}
        actions.append(['setup-' + lane, {
            'project': 'demo', 'jobset': lane, 'host': schedule['host'], 'port': 20060,
            'groupedManaged': True, 'reserveWhileCold': True, 'scalerElection': True, **attach,
            'source': pg('source_' + lane), 'ledger': pg('ledger_' + lane), 'managed': pg('managed'),
            'evaluationPlacement': queue['evaluationPlacement'], 'rule': queue['rule'],
            'invocationRange': evaluation['invocationRange'], 'evaluationResourceLimits': evaluation['resourceLimits']}])
    return files, actions + [['install-rosters', roster]]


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
