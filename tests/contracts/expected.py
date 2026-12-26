"""Independent wire examples. No renderer, baseline snapshot or saved record as oracle."""
from hashlib import sha256
import json


DNS = '.hydra-fleet.svc.cluster.local'
SERVICE = '/run/hydra/postgres/pg_service.conf'
AUTH = {lane: 'hydra-journal-v1:' + lane * 64 for lane in 'ab'}
LEGACY = ['--impure', '--workers', '1', '--force-recurse', '--eval-store', 'daemon']
SOURCES = {lane: {'source': f'/run/hydra-fleet/sources/{lane}.nix',
                  'evaluationArgs': LEGACY + ['--max-memory-size', '0']} for lane in 'ab'}
SLOTS = [('worker-a', '19', '81'), ('worker-b', '20', '82')]
LIMITS = [{'name': 'worker-a', 'maximum': 1}, {'name': 'worker-b', 'maximum': 1}]
ALLOCATION = [{'authority': 'lane-a', 'first': 1, 'last': 1000},
              {'authority': 'lane-b', 'first': 1001, 'last': 2000}]
SELECTION = {'name': ['ci', 'job'], 'output': 'out'}
PLACEMENTS = [{'id': name, 'worker': name, 'claimant': claimant, 'operation': operation,
               'profile': 'builder', 'targetStore': 'local', 'demand': [{'name': name, 'units': 1}]}
              for name, claimant, operation in SLOTS]
EVALUATION = {'worker': 'eval', 'claimant': '4', 'operation': '3', 'demand': [{'name': 'cpu', 'units': 1}]}
GROUP = {'scope': 'b' * 64, 'wireHistory': 'a' * 32}
DEST = {'pool': 'warm', 'resourceLimits': LIMITS, 'ledgerHistory': 'c' * 32,
        'evaluationOrigin': '3' * 64, 'realizationOrigin': '4' * 64}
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


def expected(shared):
    """The small, fixed a/b scenario in EKS coordinates, including command payloads."""
    primary = 'aa' if shared else 'ab'
    successors = 'bb' if shared else 'ba'
    setup, roster, lanes, members, fingerprints = [], [], [], [], []
    schedule = {'admissionBatch': 4, 'realizationBatch': 8, 'interval': 1000,
                'routes': [{'host': name + DNS, 'claimant': claimant, 'port': 20070, 'timeoutMs': 30000}
                           for name, claimant, _ in SLOTS]}
    mode = {'groupedManaged': True, 'reserveWhileCold': True}
    files = {}
    for i, lane in enumerate('ab'):
        source, ledger = pg('source_' + lane), pg('ledger_' + lane)
        job = {'project': 'demo', 'jobset': lane}
        endpoint = {'host': 'eval-' + primary[i] + DNS, 'port': 20060}
        successor = {'host': 'eval-' + successors[i] + DNS, 'port': 20060,
                     'authority': AUTH[successors[i]], 'maxConcurrent': 2}
        rule = dict(SELECTION, profile='lane-' + lane, authority=AUTH[primary[i]],
                    originStore='local', storeDir='/nix/store', placements=PLACEMENTS)
        invocation = {'owner': 'lane-' + lane, 'ranges': ALLOCATION}
        cpu = [{'name': 'cpu', 'maximum': 4}]
        header = {**job, **endpoint, **mode, 'scalerElection': True}
        attach = {'existingManaged': {**GROUP, **DEST}} if i else {'realizationResourceLimits': LIMITS}
        setup.append(['--attach-group' if i else 'setup', {
            **header, **attach, 'source': source, 'ledger': ledger, 'managed': pg('managed'),
            'evaluationPlacement': EVALUATION, 'rule': rule, 'invocationRange': invocation,
            'evaluationResourceLimits': cpu}])
        history = 'de'[i] * 32
        queue = {**GROUP, 'evaluationPlacement': EVALUATION, 'rule': rule,
                 'destination': dict(DEST, registry=pg('managed'), ledger=pg('managed')),
                 'evaluator': {'registry': source, 'ledger': ledger, 'pool': 'evaluation',
                               'ledgerHistory': history, 'evaluationOrigin': '15'[i] * 64,
                               'realizationOrigin': '26'[i] * 64, 'invocationRange': invocation,
                               'resourceLimits': cpu}}
        fingerprints.append(dict(job, rule=rule, evaluatorLedgerHistory=history, invocationRange=invocation))
        lanes.append(dict(job, managedWarmQueue=queue))
        members.append({**mode, **job, 'managedSuccessor': successor, 'remote': {
            'managedWarmQueue': queue, 'profiles': [dict(job, profile='lane-' + lane)],
            'evaluator': dict(endpoint, authority=AUTH[primary[i]], iets='/bin/iets'),
            'registry': {'backend': 'postgres', 'executable': '/bin/psql', 'postgres': source}}})
        receipt = dict(header, managedWarmQueue=queue)
        select = dict(receipt, managedSuccessor=successor, trustDirectSuccess=True)
        full = dict(select, managedSuccessorPolicy=POLICY)
        roster.extend([['--install-managed-successors', select],
                       ['--install-managed-successor-selection', select], ['--install-roster', full]])
        files[f'lane-{lane}-schedule.json'] = {**receipt, **schedule}
        files[f'reconcile-{lane}.json'] = full
    files['gateway.json'] = {
        'jobsets': [dict(SOURCES[l], project='demo', name=l, selections=[SELECTION]) for l in 'ab'],
        'remote': {'readinessBudgetMs': 1000, 'managedWarmQueues': members}}
    files['shared-schedule.json'] = {
        **mode, **schedule, 'lanes': lanes,
        'remotePlanner': {'host': 'highs' + DNS, 'port': 50080, 'timeoutMs': 10000}}
    identity = digest(dict(GROUP, destination=DEST, lanes=fingerprints))
    if shared:
        identity = digest({'original': identity, 'authorities': list(AUTH.values()),
                           'evaluationRouting': 'shared-v1'})
    return files, setup + roster, identity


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


def pod_access(service, config):
    """Exact credential sources, consumers and privilege exceptions for the fixture."""
    worker = service.startswith('worker-')
    daemon = service in ('eval-a', 'eval-b', 'staging-cache')
    pod = {'automountServiceAccountToken': False}
    restricted = {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']},
                  'readOnlyRootFilesystem': True}
    if worker:
        context = {'privileged': True, 'runAsUser': 0}
        pod['serviceAccountName'] = 'hydra-cache-writer'
    else:
        pod['securityContext'] = {'seccompProfile': {'type': 'RuntimeDefault'}}
        context = restricted
        if not daemon:
            pod['securityContext']['fsGroup'] = 1000
            context = dict(restricted, runAsUser=1000, runAsGroup=1000, runAsNonRoot=True)

    def container(name, mounts, env=None):
        fields = dict(name=name, securityContext=context, volumeMounts=mounts)
        if env:
            fields['env'] = env
        return fields

    def secret(name, key, mode=0o400):
        return {'name': name, 'secret': {'secretName': 'hydra-' + key, 'defaultMode': mode}}

    def ro(name, path):
        return {'name': name, 'mountPath': path, 'readOnly': True}

    tmp = {'name': 'tmp', 'emptyDir': {}}
    scratch = {'name': 'tmp', 'mountPath': '/tmp'}
    pg = ro('postgres', '/run/hydra/postgres')
    cm = {'name': 'config', 'configMap': {'name': config}}
    if worker:
        pod['volumes'] = [dict(cm, name='worker'), secret('postgres', 'postgres-worker'),
                          secret('cache-key', 'cache-key'), {'name': 'execution', 'emptyDir': {}}]
        mounts = [ro('worker', '/run/hydra/worker'), pg, ro('cache-key', '/run/hydra-cache'),
                  {'name': 'execution', 'mountPath': '/execution'}]
        pod['containers'] = [container('worker', mounts, [
            {'name': 'HYDRA_WORKER_INSTANCE', 'valueFrom': {'fieldRef': {'apiVersion': 'v1', 'fieldPath': 'metadata.uid'}}},
            {'name': 'AWS_CA_BUNDLE', 'value': '/etc/ssl/certs/ca-bundle.crt'},
            {'name': 'NIX_CONFIG', 'value': 'substitute = false\nsubstituters =\nrequire-sigs = true\n'
             'narinfo-cache-negative-ttl = 0\nnarinfo-cache-positive-ttl = 0\ntrusted-public-keys = fixture:AAAA\n'}])]
    elif daemon:
        paths = {'nix-store': '/nix/store', 'nix-socket': '/nix/var/nix/daemon-socket', 'nix-roots': '/var/lib/hydra-nix'}
        host = [dict(name=k, hostPath={'path': v, 'type': 'DirectoryOrCreate'}) for k, v in paths.items()]
        mounts = [ro('nix-store', '/host/nix/store'), ro('nix-socket', paths['nix-socket']),
                  dict(name='nix-roots', mountPath=paths['nix-roots'], readOnly=False)]
        if service == 'staging-cache':
            pod['volumes'] = host + [secret('staging-key', 'staging-key'), tmp]
            pod['containers'] = [container('staging', mounts + [ro('staging-key', '/run/hydra-staging'), scratch])]
        else:
            pod['volumes'] = host + [cm, secret('postgres', 'postgres-' + service), tmp]
            pod['initContainers'] = [container('prepare', mounts + [scratch])]
            pod['containers'] = [container('evaluator', mounts + [scratch, ro('config', '/run/hydra/evaluator'), pg], [
                {'name': 'IETS_CACHE', 'value': 'false'},
                {'name': 'HYDRA_EVALUATOR_CONFIG', 'value': '/run/hydra/evaluator/evaluator.json'}])]
    elif service == 'highs':
        pod.update(volumes=[tmp], containers=[container('planner', [scratch])])
    else:
        role = 'control'
        mount = ro('config', '/run/hydra/config')
        if service == 'scaler':
            role = 'worker'
            pod['serviceAccountName'] = 'hydra-scaler'
            mount = ro('scaler', '/run/hydra/scaler')
            cm = {'name': 'scaler', 'projected': {'defaultMode': 0o440, 'sources': [
                {'configMap': {'name': config}},
                {'configMap': {'name': 'kube-root-ca.crt', 'items': [{'key': 'ca.crt', 'path': 'ca.crt'}]}},
                {'serviceAccountToken': {'expirationSeconds': 3600, 'path': 'token'}}]}}
        pod['volumes'] = [cm, tmp, secret('postgres', 'postgres-' + role, 0o440),
                          {'name': 'pg-private', 'emptyDir': {'medium': 'Memory', 'sizeLimit': '1Mi'}}]
        pod['initContainers'] = [container('prepare-postgres', [ro('postgres', '/source'),
                                              {'name': 'pg-private', 'mountPath': '/target'}])]
        pod['initContainers'][0]['command'] = [
            '/bin/install', '-m', '0400', '/source/pg_service.conf', '/source/ca.pem', '/target/']
        mounts = [mount, ro('pg-private', '/run/hydra/postgres'), scratch]
        env = [{'name': 'LEAN_NUM_THREADS', 'value': '2'}, {'name': 'HOME', 'value': '/tmp'}]
        roles = ['scheduler', 'observer', 'reconciler-a', 'reconciler-b'] if service == 'coordinator' else [service]
        pod['containers'] = [container(name, mounts, env) for name in roles]
        if service == 'gateway':
            pod['containers'].append(container('proxy', [scratch]))
    return pod
