"""Independent paired/shared checks, then counterexamples against the same checks."""
from configparser import ConfigParser
from copy import deepcopy
from difflib import unified_diff
import json
from pathlib import Path
import sys

from actions import ec2_commands, eks_commands
from expected import (AUTH, DEST, DNS, GROUP, LEGACY, LIMITS, POLICY, SLOTS, SOURCES,
                      as_ec2, digest, encode, evaluator, expected, pg, pod_access)


def check(label, actual, wanted):
    # JSON types matter here (in Python True == 1). Arrays stay ordered.
    if encode(actual) != encode(wanted):
        def lines(value):
            return json.dumps(value, indent=2, sort_keys=True).splitlines()
        diff = unified_diff(lines(wanted), lines(actual), 'expected', 'observed', lineterm='')
        raise AssertionError(label + '\n' + '\n'.join(diff)[:1500])


def privileges(case):
    grants = {'control': ['source_a', 'ledger_a', 'source_b', 'ledger_b', 'managed'],
              'worker': ['managed'], 'eval-a': ['journal_a'], 'eval-b': ['journal_b']}

    def login(text, role, ca, password='fixture-only', options=None):
        conf = ConfigParser(interpolation=None)
        conf.optionxform = str
        conf.read_string(text)
        check('service privileges', {db: dict(conf[db]) for db in conf.sections()}, {
            db: {'user': 'hydra_' + role.replace('-', '_'), 'dbname': db, 'host': 'writer.invalid',
                 'port': '5432', 'sslmode': 'verify-full', 'sslrootcert': ca, 'password': password,
                 **(options or {})} for db in grants[role]})

    for platform, ca in [('ec2', '/run/hydra-fleet/ca.pem'), ('eks', '/run/hydra/postgres/ca.pem')]:
        services = case[platform]['pg']
        check('database roles', sorted(services), sorted(grants))
        for role in grants:
            login(services[role], role, ca)

    assignments = {'control1': 'control', 'control2': 'control', 'worker1': 'worker', 'worker2': 'worker',
                   'evaluator1': 'eval-a', 'evaluator2': 'eval-b'}
    extra = {'control': ['input-key'], 'worker': ['signing', 'trusted']}
    options = {'keepalives': '1', 'keepalives_idle': '10', 'keepalives_interval': '5',
               'keepalives_count': '3', 'tcp_user_timeout': '30000'}
    hosts = case['ec2']['hosts']
    check('host inventory', sorted(hosts), sorted(assignments))
    for name, role in assignments.items():
        host = hosts[name]
        check('host assignment', [host['name'], host['role'], host['databases'], host['credentials']],
              [name, name[:-1], grants[role], ['password', 'ca.pem'] + extra.get(role, [])])
        login(host['pg'], role, '/run/hydra-fleet/ca.pem', '@PASSWORD@', options if role == 'control' else None)
        journal = case['ec2']['journals'][role[-1]] if role.startswith('eval-') else None
        check('host journal', host.get('journal'), journal)


def resources(objects, kind):
    selected = [obj for obj in objects if obj['kind'] == kind]
    result = {obj['metadata']['name']: obj for obj in selected}
    assert len(result) == len(selected), f'duplicate {kind}'
    return result


def manifests(eks):
    objects = eks['objects']
    # Reject unexamined workload kinds and cluster-wide grants. All of the
    # fixture's credential consumers are namespaced Deployments.
    covered = {'Namespace', 'Deployment', 'ConfigMap', 'ServiceAccount', 'Role', 'RoleBinding',
               'Service', 'NetworkPolicy', 'PodDisruptionBudget'}
    check('unexamined kinds', sorted({obj['kind'] for obj in objects} - covered), [])
    for obj in objects:
        if obj['kind'] != 'Namespace':
            check('resource namespace', obj['metadata'].get('namespace'), 'hydra-fleet')
    roles, bindings = resources(objects, 'Role'), resources(objects, 'RoleBinding')
    check('scaler roles', [list(roles), list(bindings)], [['hydra-scaler'], ['hydra-scaler']])
    check('scaler privileges', roles['hydra-scaler']['rules'], [
        {'apiGroups': ['apps'], 'resources': ['deployments'], 'resourceNames': ['worker-a', 'worker-b'],
         'verbs': ['get', 'patch']},
        {'apiGroups': ['apps'], 'resources': ['replicasets'], 'verbs': ['list']},
        {'apiGroups': [''], 'resources': ['pods'], 'verbs': ['list']}])
    binding = bindings['hydra-scaler']
    check('scaler subjects', binding['subjects'], [
        {'kind': 'ServiceAccount', 'name': 'hydra-scaler', 'namespace': 'hydra-fleet'}])
    check('scaler role', binding['roleRef'],
          {'kind': 'Role', 'name': 'hydra-scaler', 'apiGroup': 'rbac.authorization.k8s.io'})
    accounts = ['hydra-cache-reader', 'hydra-cache-writer', 'hydra-scaler']
    check('account credentials', resources(objects, 'ServiceAccount'), {
        name: {'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': {'name': name, 'namespace': 'hydra-fleet'}}
        for name in accounts})
    names = {'gateway', 'coordinator', 'scaler', 'eval-a', 'eval-b', 'worker-a', 'worker-b', 'highs', 'staging-cache'}
    deployments = resources(objects, 'Deployment')
    check('service names', sorted(deployments), sorted(names))
    maps = resources(objects, 'ConfigMap')
    configs = {}
    for name, cm in maps.items():
        service = name.rsplit('-', 1)[0]
        check('config hash', name, service + '-' + digest(cm['data'])[:10])
        assert cm['immutable'] is True
        configs[service] = {k: json.loads(v) for k, v in cm['data'].items()}
        check('canonical config bytes', cm['data'], {k: encode(v) for k, v in configs[service].items()})
    check('config map count', len(maps), 7)
    check('config owners', sorted(configs), sorted(names - {'highs', 'staging-cache'}))
    # Compare an allowlist, not a scan for known secret volume keys. Thus
    # envFrom, secretKeyRef, extra sidecars, image pull secrets, host mounts
    # and new projected sources cannot bypass the role's declared access.
    scheduling = {'terminationGracePeriodSeconds', 'topologySpreadConstraints', 'affinity', 'nodeSelector', 'tolerations'}
    program = {'image', 'command', 'args', 'ports', 'resources', 'readinessProbe'}
    for service, dep in deployments.items():
        spec = dep['spec']['template']['spec']
        access = {k: v for k, v in spec.items() if k not in scheduling}
        for kind in ('initContainers', 'containers'):
            if kind in spec:
                access[kind] = []
                for container in spec[kind]:
                    # This command sets the effective secret mode, not merely
                    # the requested mode of the projected fsGroup volume.
                    ignored = program
                    if container['name'] == 'prepare-postgres':
                        ignored = program - {'command', 'args'}
                    access[kind].append({k: v for k, v in container.items() if k not in ignored})
        config = next((n for n in maps if n.rsplit('-', 1)[0] == service), None)
        check('pod access: ' + service, access, pod_access(service, config))
    check('gateway map', configs['gateway'], {'gateway.json': eks['configs']['gateway.json']})
    check('coordinator map', configs['coordinator'],
          {k: v for k, v in eks['configs'].items() if k != 'gateway.json'})
    check('scaler config files', sorted(configs['scaler']), ['kubeconfig', 'scaler.json'])
    check('scaler login', configs['scaler']['kubeconfig'], {
        'kind': 'Config', 'apiVersion': 'v1', 'current-context': 'hydra',
        'clusters': [{'name': 'local', 'cluster': {'server': 'https://kubernetes.default.svc',
                                                   'certificate-authority': '/run/hydra/scaler/ca.crt'}}],
        'contexts': [{'name': 'hydra', 'context': {'cluster': 'local', 'namespace': 'hydra-fleet', 'user': 'scaler'}}],
        'users': [{'name': 'scaler', 'user': {'tokenFile': '/run/hydra/scaler/token'}}]})
    return configs


def hosts(files, maps):
    pool = dict(GROUP, postgres=pg('managed'), history=DEST['ledgerHistory'], pool='warm', resourceLimits=LIMITS)
    members, workers = [], []
    for i, (name, claimant, _) in enumerate(SLOTS, start=1):
        lane = name[-1]
        listener = {'evaluator.json': dict(evaluator(lane), prelaunchAuthority=AUTH[lane])}
        check('listener slot', maps['eval-' + lane], listener)
        check('static listener', files[f'evaluator{i}'], as_ec2(listener))
        worker = {'worker.json': dict(pool, claimant=claimant, claimants=['19', '20'],
                  directory='/execution', host='0.0.0.0', port=20070, importAdvertisedSignatures=True,
                  launchScopes=[{'key': 'builder', 'systems': ['x86_64-linux']}],
                  advertisedDerivationCaches={'builder': 'http://staging-cache' + DNS + ':8081'},
                  publicationCache={'privateS3Cache': {'region': 'us-east-2', 'bucket': 'fixture-cache'},
                                    'signingKey': '/run/hydra-cache/signing-key'})}
        check('worker slot', maps[name], worker)
        check('static worker', files[f'worker{i}'], as_ec2(worker))
        members.append(dict(host=f'worker{i}', port=20070, claimant=claimant, drainRequested=False, timeoutMs=3000))
        workers.append(dict(name=name, uid='uid-' + lane, claimant=claimant, baseline=False))
    check('fixed hosts', files['control1']['host-group.json'],
          dict(as_ec2(pool), allowDrain=True, allowReopen=False, quietMs=2000, claimants=['19', '20'], members=members))
    check('scaler', maps['scaler']['scaler.json'], dict(pool, workers=workers, electionQuietMs=10000,
          graceMs=30000, intervalMs=1000, parallelism=2, kubernetes={'kubectl': '/bin/kubectl',
          'namespace': 'hydra-fleet', 'kubeconfig': '/run/hydra/scaler/kubeconfig'}))


def verify(case, shared):
    configs, actions, identity = expected(shared)
    privileges(case)
    for host in case['ec2']['hosts'].values():
        check('controller-only roster', 'rosterPlan' in host, host['role'] == 'control')
    for platform in ('ec2', 'eks'):
        candidate = case[platform]
        refusals = ['group', 'history', 'wire', 'election', 'cold', 'wrongProfile', 'wrongLedger',
                    'placementOrder', 'wrongAuthority', 'missingAuthority', 'switchedJournals', 'wrongJournal',
                    'overlappingRange', 'alteredPolicy', 'changedBindings', 'changedConfigHash',
                    'bootstrapPort', 'nonIntegerPort', 'bootstrapHost', 'replayHost', 'replayPort']
        if platform == 'eks':
            check('A-only prefix', candidate['prepared'], True)
            refusals += ['firstHost', 'firstPort', 'firstAuthority', 'firstGroup', 'firstHistory',
                         'firstPolicy', 'firstJournal', 'secondReceipt', 'secondHistory',
                         'oldLimitsAtBootstrap', 'legacyWithoutConsent', 'changedSource']
            if shared:
                refusals += ['legacyAdoption', 'peerEndpoint', 'missingRecovery', 'aliasedRecovery']
        check('receipt refusals', candidate['refused'], dict.fromkeys(refusals, True))
        record = candidate['saved']
        check('replay', candidate['replay'], record)
        check('installation fingerprint', record['safety_fingerprint'], identity)
        check('sources', record['sources'], SOURCES)
        check('physical journals', record['authorities'], list(AUTH.values()))
        check('successors', record['successors'], {'a': 'b', 'b': 'b' if shared else 'a'})
        check('record version', record['version'], 1)
        check('routing', [record['evaluationRouting']] if 'evaluationRouting' in record else [],
              ['shared-v1'] if shared else [])
    eks = case['eks']
    if not shared:
        check('legacy adoption', eks['adopted'], eks['saved'])
        old = deepcopy(eks['saved'])
        for s in old['sources'].values():
            s['evaluationArgs'] = LEGACY
        old['receipt_b']['managedWarmQueue']['evaluator']['resourceLimits'] = [{'name': 'cpu', 'maximum': 1}]
        check('legacy replay', eks['legacy'], old)
    check('wire configs', eks['configs'], configs)
    files = case['ec2']['files']
    check('fixed control agreement', files['control1'], files['control2'])
    check('control parity', {k: v for k, v in files['control1'].items() if k != 'host-group.json'},
          as_ec2(eks['configs']))
    hosts(files, manifests(eks))
    journals = [['--provision-journal', evaluator(slot)] for slot in 'ab']
    check('action contract', eks['actions'], journals + actions)
    check('action parity', case['ec2']['actions'], as_ec2(eks['actions']))


def mutations(original):
    # Each seeded error must fail the specific check that guards it. In
    # particular, an identical change to both transports must still fail.
    count = 0

    def reject(label, change):
        nonlocal count
        case = deepcopy(original)
        change(case)
        try:
            verify(case, True)
        except AssertionError as exc:
            if str(exc).partition('\n')[0] != label:
                raise
            count += 1
        else:
            raise AssertionError('missed mutation: ' + label)

    def reorder(case):
        for platform in ('ec2', 'eks'):
            trace = case[platform]['actions']
            trace[4], trace[5] = trace[5], trace[4]

    def omit_from_full_roster(case):
        for platform in ('ec2', 'eks'):
            del case[platform]['actions'][-1][1]['managedSuccessorPolicy']

    def swap_journals(case):
        trace = case['ec2']['actions']
        trace[0], trace[1] = trace[1], trace[0]

    def pod(case, service):
        return resources(case['eks']['objects'], 'Deployment')[service]['spec']['template']['spec']

    control = {'name': 'hydra-postgres-control'}
    reject('pod access: worker-a', lambda c: pod(c, 'worker-a')['containers'][0].update(envFrom=[{'secretRef': control}]))
    reject('pod access: eval-a', lambda c: pod(c, 'eval-a')['containers'][0]['securityContext'].update(privileged=True))
    reject('pod access: eval-b', lambda c: pod(c, 'eval-b')['initContainers'][0].update(
        env=[{'name': 'PGPASSWORD', 'valueFrom': {'secretKeyRef': dict(control, key='password')}}]))
    reject('pod access: gateway', lambda c: pod(c, 'gateway')['initContainers'][0]['securityContext'].update(runAsUser=0))
    reject('pod access: gateway', lambda c: pod(c, 'gateway')['initContainers'][0]['command'].__setitem__(2, '0644'))
    reject('pod access: scaler', lambda c: pod(c, 'scaler')['volumes'][0]['projected']['sources'][-1][
        'serviceAccountToken'].update(expirationSeconds=7200))
    reject('action parity', swap_journals)
    reject('service privileges', lambda c: c['ec2']['hosts']['worker1'].update(pg=c['ec2']['hosts']['control1']['pg']))
    reject('action contract', reorder)
    reject('action contract', omit_from_full_roster)
    reject('action parity', lambda c: c['ec2']['actions'][4][1].update(managedSuccessorPolicy=POLICY))
    reject('action contract', lambda c: c['eks']['actions'][3][1]['existingManaged'].update(scope='foreign'))
    reject('wire configs', lambda c: c['eks']['configs']['reconcile-b.json']['managedSuccessor'].update(authority=AUTH['a']))
    reject('wire configs', lambda c: c['eks']['configs']['reconcile-a.json']['managedWarmQueue']['rule']['placements'].reverse())
    reject('service privileges', lambda c: c['ec2']['pg'].update(worker=c['ec2']['pg']['control']))
    reject('scaler privileges', lambda c: resources(c['eks']['objects'], 'Role')['hydra-scaler']['rules'][0]['verbs'].append('delete'))
    reject('config hash', lambda c: next(iter(resources(c['eks']['objects'], 'ConfigMap').values()))['data'].update(extra='{}'))
    reject('receipt refusals', lambda c: c['ec2']['refused'].update(replayHost=False))
    reject('receipt refusals', lambda c: c['eks']['refused'].update(missingRecovery=False))
    return count


def main(fixture, role, entry):
    if not __debug__:
        raise RuntimeError("run contracts without Python optimization")
    cases = json.loads(Path(fixture).read_text())
    assert cases['refusedFixed'] is True
    for mode in ('paired', 'shared'):
        case = cases[mode]
        shared = mode == 'shared'
        case['ec2']['actions'] = ec2_commands(role, case['ec2'], shared)
        case['eks']['actions'] = eks_commands(Path(entry).resolve(), case['eks'], shared)
        verify(case, shared)
        refused = sum(len(part['refused']) for part in case.values())
        print(f'{mode}: two journals, setup, attach and six ordered roster calls per platform; {refused} refused inputs')
    print(mutations(cases['shared']), 'seeded mutations detected')


if __name__ == '__main__':
    main(*sys.argv[1:])
