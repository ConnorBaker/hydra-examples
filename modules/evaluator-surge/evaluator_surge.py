"""Experimental 2+1 listener pool. Requires the instance-drain RPC, NOT the deployment pin.

Two Deployment replicas provide a floor. Only a standalone, never-restarted
surge Pod can be retired. A single serialized owner drives one mutation per
pass; the Pod is the write-ahead record across lost replies and restarts.
"""
import json
import re
import subprocess
import sys
import time

from listener_drain import canonical, check_report, require


POOL = 'hydra.io/listener-pool'
ROUTE = 'hydra.io/serve'
ROLE = 'hydra.io/listener-role'
INTENT = 'hydra.io/withdrawal'
PROOF = 'hydra.io/receipt'
PROGRAM = '/bin/hydra-evaluator-worker'
FILE = '/run/hydra/evaluator/evaluator.json'
PORT = 20060


def owned_by(obj, kind, uids):
    owners = [o for o in obj['metadata'].get('ownerReferences', []) if o.get('controller')]
    return len(owners) == 1 and owners[0]['kind'] == kind and owners[0]['uid'] in uids


def starting(pod):
    status = pod.get('status', {})
    return (pod['metadata'].get('deletionTimestamp') or status.get('phase') in (None, 'Pending')
            or (status['phase'] == 'Running' and not any(c['ready'] for c in status.get('containerStatuses', []))))


def field(key):
    return key.replace('/', '~1')


class Pool:
    def __init__(self, namespace, name, config, image, postgres, authority, epoch, private):
        for value in (namespace, name, config, postgres):
            require(re.fullmatch('[a-z][a-z0-9-]{0,54}[a-z0-9]', value), 'invalid Kubernetes binding')
        require(re.fullmatch('hydra-journal-v1:[0-9a-f]{64}', authority)
                and type(epoch) is int and epoch >= 0, 'invalid journal')
        self.namespace, self.name, self.config = namespace, name, config
        self.image, self.postgres = image, postgres
        self.authority, self.epoch = authority, epoch
        self.init = private['init'] | {'image': image, 'imagePullPolicy': 'IfNotPresent'}
        self.volume = private['volume']
        require(self.init['command'] == ['/bin/install', '-m', '0400', '/source/pg_service.conf',
                                         '/source/ca.pem', '/target/'] and self.volume['name'] == 'pg-private',
                'wrong PostgreSQL initializer')
        self.extra = name + '-surge'
        self.selector = {POOL: name, ROUTE: 'yes'}
        self.cooling = None

    def template(self, role):
        # No shell supervisor, managed producer, shared store or detached
        # service. Hydra generates a fresh listenerInstance at each exec.
        return {'metadata': {'labels': self.selector | {ROLE: role}}, 'spec': {
            'restartPolicy': 'Never' if role == 'surge' else 'Always',
            'automountServiceAccountToken': False,
            'securityContext': {'fsGroup': 1000, 'seccompProfile': {'type': 'RuntimeDefault'}},
            'initContainers': [self.init],
            'containers': [{
                'name': 'evaluator', 'image': self.image, 'imagePullPolicy': 'IfNotPresent',
                'command': [PROGRAM], 'args': ['--serve-postgres', FILE, f'0.0.0.0:{PORT}'],
                'readinessProbe': {'grpc': {'port': PORT}, 'periodSeconds': 2},
                'securityContext': {'runAsNonRoot': True, 'runAsUser': 1000, 'runAsGroup': 1000,
                                    'readOnlyRootFilesystem': True, 'allowPrivilegeEscalation': False,
                                    'capabilities': {'drop': ['ALL']}},
                'resources': {'requests': {'cpu': '500m', 'memory': '1Gi'}},
                'volumeMounts': [{'name': 'config', 'mountPath': '/run/hydra/evaluator', 'readOnly': True},
                                 {'name': 'pg-private', 'mountPath': '/run/postgres', 'readOnly': True},
                                 {'name': 'tmp', 'mountPath': '/tmp'}],
            }],
            'volumes': [{'name': 'config', 'configMap': {'name': self.config}},
                        {'name': 'postgres', 'secret': {'secretName': self.postgres, 'defaultMode': 256}},
                        {'name': 'tmp', 'emptyDir': {}}, self.volume],
        }}

    def surge(self):
        pod = self.template('surge')
        pod['metadata'].update(name=self.extra, namespace=self.namespace)
        return {'kind': 'Pod', 'apiVersion': 'v1', **pod}

    def command(self, *args, body=None, draining=False):
        result = subprocess.run(['kubectl', '-n', self.namespace, '--request-timeout=15s', *args],
                                input=None if body is None else canonical(body), capture_output=True,
                                text=True, timeout=25)
        busy = (draining and result.returncode == 1 and 'wait for completion before removal' in result.stderr)
        if not busy:
            result.check_returncode()
        data = json.loads(result.stdout)
        if draining:
            require(data['draining'] is True and data['safeToRemove'] is not busy, 'unconfirmed drain')
        return data

    def get(self, *args):
        return self.command('get', *args, '-o', 'json')

    def listener(self, pod, instance=None, drain=False):
        require(not drain or instance is not None, 'unbound drain')
        target = ['--expected-instance', instance] if instance else []
        report = self.command('exec', pod['metadata']['name'], '-c', 'evaluator', '--', PROGRAM,
                              '--drain-listener' if drain else '--inspect-listener', FILE,
                              f'127.0.0.1:{PORT}', *target, draining=drain)
        return check_report(report, self.authority, self.epoch, instance)

    def verify_config(self):
        cm = self.get('configmap', self.config)
        config = json.loads(cm['data']['evaluator.json'])
        require(cm.get('immutable') is True and not cm['metadata'].get('deletionTimestamp')
                and config['prelaunchAuthority'] == self.authority
                and canonical(config['postgresJournal']['epoch']) == canonical(self.epoch)
                and not {'managedIets', 'listenerInstance', 'journal', 'sqlite'}.intersection(config),
                'expected immutable, in-process PostgreSQL evaluator')
        return cm['metadata']['uid']

    def verify_floor(self, floor):
        dep = self.get('deployment', self.name)
        spec = dep['spec']
        require(not dep['metadata'].get('deletionTimestamp') and spec['replicas'] == 2
                and spec['selector'] == {'matchLabels': {POOL: self.name, ROLE: 'floor'}},
                'unexpected floor selector or scale')
        sets = {rs['metadata']['uid'] for rs in self.get('replicasets', '-l', f'{POOL}={self.name}')['items']
                if not rs['metadata'].get('deletionTimestamp') and rs['spec']['replicas'] == 2
                and owned_by(rs, 'Deployment', {dep['metadata']['uid']})}
        require(len(sets) == 1 and all(owned_by(p, 'ReplicaSet', sets) for p in floor),
                'wrong floor owner or rollout in progress')
        for pod in floor:
            self.verify_pod(pod, 'floor')

    def verify_pod(self, pod, role):
        meta, spec, status = pod['metadata'], pod['spec'], pod['status']
        desired = self.template(role)['spec']
        [container] = spec['containers']
        [expected] = desired['containers']
        [init] = spec['initContainers']
        labels = meta['labels']
        require(meta['namespace'] == self.namespace and labels[POOL] == self.name and labels[ROLE] == role
                and not meta.get('deletionTimestamp') and spec['restartPolicy'] == desired['restartPolicy']
                and not any(spec.get(k) for k in ('ephemeralContainers', 'hostPID', 'hostNetwork'))
                and spec['automountServiceAccountToken'] is False
                and not any(container.get(k) for k in ('lifecycle', 'env', 'envFrom', 'restartPolicy', 'restartPolicyRules'))
                and all(container[k] == expected[k] for k in ('name', 'image', 'args', 'command', 'volumeMounts'))
                and all(init[k] == self.init[k] for k in ('name', 'command', 'image', 'volumeMounts'))
                and not any(init.get(k) for k in ('args', 'restartPolicy', 'restartPolicyRules'))
                and len(spec['volumes']) == 4 and spec['volumes'][3] == self.volume
                and spec['volumes'][0]['configMap']['name'] == self.config
                and spec['volumes'][1]['secret']['secretName'] == self.postgres
                and spec['volumes'][2].get('emptyDir') == {}, 'unexpected listener supervision or configuration')
        [state] = status['containerStatuses']
        require(status['phase'] == 'Running' and state['ready'] and 'running' in state['state']
                and state['name'] == 'evaluator' and state['imageID'] and state['containerID'], 'listener not ready')
        if role == 'surge':
            require(meta['name'] == self.extra and not meta.get('ownerReferences') and state['restartCount'] == 0,
                    'surge must be a standalone single-execution Pod')
        else:
            require(labels[ROUTE] == 'yes', 'not a floor replica')
        return state

    def routed(self):
        svc = self.get('service', self.name)
        require(svc['spec']['selector'] == self.selector and not svc['spec'].get('publishNotReadyAddresses'),
                'ambiguous evaluator routes')
        [port] = svc['spec']['ports']
        require(port['port'] == PORT and port['targetPort'] == PORT and port['protocol'] == 'TCP',
                'wrong Service binding')
        slices = self.get('endpointslices', '-l', 'kubernetes.io/service-name=' + self.name)['items']
        require(all(owned_by(s, 'Service', {svc['metadata']['uid']}) for s in slices),
                'EndpointSlice belongs to a different Service')
        for item in slices:
            if item['endpoints']:
                [target] = item['ports']
                require(target['port'] == PORT and target['protocol'] == 'TCP', 'wrong EndpointSlice binding')
        # K3s publishes the initial empty slice with endpoints: null.
        return {e['targetRef']['uid'] for s in slices if s['endpoints'] is not None
                for e in s['endpoints'] if e['conditions'].get('ready') is True}

    def patch(self, pod, *changes):
        meta = pod['metadata']
        checks = [{'op': 'test', 'path': '/metadata/' + k, 'value': meta[k]} for k in ('uid', 'resourceVersion')]
        return self.command('patch', 'pod', self.extra, '--type=json', '-p', canonical(checks + list(changes)), '-o', 'json')

    def delete(self, uid, version):
        # A name-only kubectl delete, even after a fresh GET, could kill a
        # replacement. Keep both preconditions inside the API transaction.
        return self.command('delete', '--raw', f'/api/v1/namespaces/{self.namespace}/pods/{self.extra}', '-f', '-',
                            body={'apiVersion': 'v1', 'kind': 'DeleteOptions',
                                  'preconditions': {'uid': uid, 'resourceVersion': version}})

    def step(self, quiet_seconds=60):
        """Re-sample demand from actual producers. No scale target or CPU inference."""
        previous, self.cooling = self.cooling, None
        config_uid = self.verify_config()
        pods = self.get('pods', '-l', f'{POOL}={self.name}')['items']
        floor = [p for p in pods if p['metadata']['labels'][ROLE] == 'floor']
        surge = [p for p in pods if p['metadata']['labels'][ROLE] == 'surge']
        require(len(pods) == len(floor) + len(surge) and len(surge) <= 1, 'unexpected pool membership')
        if len(floor) != 2 or any(starting(p) for p in floor):
            return 'waiting-floor'
        self.verify_floor(floor)
        peers = [self.listener(p) for p in floor]
        require(len({r['listenerInstance'] for r in peers}) == 2 and not any(r['draining'] for r in peers),
                'floor not serving independently')
        available = sum(r['quiescent'] for r in peers)
        base = {p['metadata']['uid'] for p in floor}
        routes = self.routed()
        if len(base) != 2 or not base <= routes:
            return 'waiting-floor'
        if not surge:
            if routes != base or available:
                return 'floor'
            self.command('create', '-f', '-', '-o', 'json', body=self.surge())
            return 'growing'
        [pod] = surge
        meta = pod['metadata']
        uid = meta['uid']
        if starting(pod):
            return 'waiting-pod'
        state = self.verify_pod(pod, 'surge')
        annotations = meta.get('annotations', {})
        record = annotations.get(INTENT)
        listener = self.listener(pod, json.loads(record)['instance'] if record else None)
        instance = listener['listenerInstance']
        require(instance not in {r['listenerInstance'] for r in peers}, 'listener identity collision')
        binding = canonical(dict(instance=instance, pod=uid, node=pod['spec']['nodeName'],
                                 container=state['containerID'], image=state['imageID'], config=config_uid,
                                 authority=self.authority, epoch=self.epoch))
        if record is None:
            require(meta['labels'][ROUTE] == 'yes' and PROOF not in annotations and not listener['draining'],
                    'unowned withdrawal')
            if routes != base | {uid} or available != 2:
                return 'serving'
            now = time.monotonic()
            # Never apply a quiet interval observed on another incarnation.
            identity = (binding, frozenset(base), frozenset(r['listenerInstance'] for r in peers))
            since = previous[1] if previous and previous[0] == identity else now
            if now - since < quiet_seconds:
                self.cooling = identity, since
                return 'cooling'
            self.patch(pod, {'op': 'replace', 'path': '/metadata/labels/' + field(ROUTE), 'value': 'no'},
                       {'op': 'add', 'path': '/metadata/annotations', 'value': annotations | {INTENT: binding}})
            return 'withdrawn'
        require(record == binding and meta['labels'][ROUTE] == 'no', 'changed withdrawal target')
        if routes != base:
            return 'waiting-routes'
        if PROOF not in annotations:
            if not listener['draining']:
                self.listener(pod, instance, drain=True)
                return 'fenced'
            if not listener['safeToRemove']:
                return 'draining'
            self.patch(pod, {'op': 'add', 'path': '/metadata/annotations/' + field(PROOF),
                             'value': listener['drainReceipt']})
            return 'receipted'
        require(listener['safeToRemove'] and annotations[PROOF] == listener['drainReceipt'],
                'stale drain receipt')
        self.delete(uid, meta['resourceVersion'])
        return 'deleting'

    def passes(self, quiet_seconds=60, interval=5):
        """Start a new observation after transport loss. Never retry a raw command."""
        backoff = interval
        while True:
            try:
                result = self.step(quiet_seconds)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError, json.JSONDecodeError) as error:
                # kubectl may have committed a conditional write. Clear the
                # quiet window and restart from the authoritative resources.
                self.cooling = None
                yield 'reconciling-' + type(error).__name__
                time.sleep(backoff)
                backoff = min(60, backoff * 2)
            else:
                yield result
                backoff = interval
                time.sleep(interval)


if __name__ == '__main__':
    with open(sys.argv[1], encoding='utf8') as source:
        pool = Pool(**json.load(source))
    for status in pool.passes():
        print(status, flush=True)
