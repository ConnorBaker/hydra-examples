"""Guest-only test: real containerd, Services, PostgreSQL and evaluator RPCs."""
from pathlib import Path
import json
import os
import subprocess
import sys
import time

from charged import Managed
from fixture import require_assertions

from evaluator_surge import Pool, POOL, ROLE, ROUTE, INTENT, PROOF, PORT

require_assertions()
image, private, ip, ca = sys.argv[1:]
namespace, name = 'scale-in', 'shared-evaluator'


def call(*args, **kw):
    result = subprocess.run(args, text=True, capture_output=True, timeout=30, **kw)
    if result.returncode:
        raise AssertionError((args[:2], result.returncode, result.stdout, result.stderr))
    return result.stdout.strip()


def wait(predicate, label, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.5)
    raise TimeoutError(label)


def create(obj):
    return json.loads(call('kubectl', 'create', '-f', '-', '-o', 'json', input=json.dumps(obj)))


def install():
    # The same service file and CA are mounted in each otherwise independent Pod.
    root = Path('/run/postgres')
    root.mkdir(mode=0o700)
    services = root / 'pg_service.conf'
    (root / 'ca.pem').write_bytes(Path(ca).read_bytes())
    services.touch(mode=0o600)
    services.write_text('[journal]\nhost=rds.hydra.internal\nhostaddr=' + ip + '\nport=5432\n'
                        'sslmode=verify-full\nsslrootcert=/run/postgres/ca.pem\ndbname=shared\n'
                        'user=evaluator\npassword=only-in-this-guest\n')
    os.environ['PGSERVICEFILE'] = str(services)
    config = dict(postgresJournal=dict(service='journal', serviceFile=str(services), epoch=0),
                  profiles=[dict(key=k, source=f'/tmp/{k}.nix') for k in ('a', 'b')],
                  iets='/bin/report-producer', reportAdmissionBytes=65536)
    config['profiles'].append(dict(key='lane-a', source='/tmp/managed.nix'))
    cfg = Path('/run/provision.json')
    cfg.write_text(json.dumps(config))
    authority = call('hydra-evaluator-worker', '--provision-journal', str(cfg))
    config['prelaunchAuthority'] = authority
    binding = dict(namespace=namespace, name=name, image=image, config='shared-config',
                   postgres='shared-journal', authority=authority, epoch=0, private=json.loads(Path(private).read_text()))
    pool = Pool(**binding)
    create(dict(apiVersion='v1', kind='Namespace', metadata=dict(name=namespace)))

    def resource(kind, key, **values):
        return create(dict(apiVersion='apps/v1' if kind == 'Deployment' else 'v1', kind=kind,
                           metadata=dict(name=key, namespace=namespace), **values))

    resource('Secret', pool.postgres, immutable=True, stringData={p.name: p.read_text() for p in root.iterdir()})
    resource('ConfigMap', pool.config, immutable=True, data={'evaluator.json': json.dumps(config)})
    svc = resource('Service', name, spec=dict(selector=pool.selector, ports=[dict(port=PORT)]))
    resource('Deployment', name, spec=dict(replicas=2, selector=dict(matchLabels={POOL: name, ROLE: 'floor'}),
                                           template=pool.template('floor')))
    return binding, svc['spec']['clusterIP']


def psql(text):
    return call('psql', '-XAtw', '-v', 'ON_ERROR_STOP=1', '-d', 'service=journal', '-c', text)


def journal():
    return psql("SELECT invocation,number,next_ordinal,CASE WHEN outcome IS NULL THEN 'f' "
                "WHEN convert_from(outcome,'UTF8')='\"completed\"' THEN 't' ELSE 'failed' END "
                'FROM hydra_evaluation_journal.attempts WHERE invocation <> 101 ORDER BY invocation')


def pods():
    return sorted(pool.get('pods')['items'], key=lambda p: p['metadata']['name'])


def extra():
    return pool.get('pod', pool.extra)


def ready(n):
    items = pods()
    ids = {p['metadata']['uid'] for p in items}
    if len(ids) == n and ids == pool.routed():
        return [p for p in items if p['metadata']['labels'][ROLE] == 'floor']


def rpc(pod, action, run, expected=None):
    host = pod['status']['podIP'] if isinstance(pod, dict) else pod
    key = 'a' if run % 2 else 'b'
    answer = call('probe', host, pool.authority, action, key, str(run), '/bin/report-producer')
    if expected is not None:
        assert answer == expected, (answer, expected)
    return answer


def inside(p, *args):
    return call('kubectl', '-n', namespace, 'exec', p['metadata']['name'], '-c', 'evaluator', '--', *args)


def release(p):
    inside(p, '/bin/touch', '/tmp/released')


def proc(p):
    cid = p['status']['containerStatuses'][0]['containerID'].removeprefix('containerd://')
    row = json.loads(call('k3s', 'crictl', 'inspect', cid))
    assert row['status']['state'] == 'CONTAINER_RUNNING' and row['status']['id'] == cid
    pid = row['info']['pid']
    assert pid > 1 and Path(f'/proc/{pid}/exe').resolve().name == 'hydra-lean-evaluator'
    return cid, pid


def gone(cid, pid):
    live = json.loads(call('k3s', 'crictl', 'ps', '-o', 'json'))['containers']
    return not Path(f'/proc/{pid}').exists() and cid not in {c['id'] for c in live}


def until(action, transient=()):
    def check():
        result = pool.step(quiet_seconds=0)
        assert result in (action, *transient), (action, result)
        return result == action
    wait(check, action)


class Uncertain(Pool):
    # Lose a reply *after* the real operation succeeds. Reconcile in the same
    # loop, including the controller's actual transport exception handling.
    lose = None

    def command(self, *args, **kwargs):
        value = super().command(*args, **kwargs)
        if self.lose and self.lose in args:
            self.lose = None
            raise subprocess.TimeoutExpired(args[:1], 25)
        return value


def lose_reply(action, command):
    controller.lose = command
    assert next(passes) == 'reconciling-TimeoutExpired' and controller.lose is None
    print('Discarded committed reply:', action)


def reject_delete(uid, version, reason):
    try:
        pool.delete(uid, version)
    except subprocess.CalledProcessError as error:
        assert '(Conflict)' in error.stderr and reason in error.stderr, error.stderr
    else:
        raise AssertionError('stale Pod deletion accepted')


def cycle():
    first, second = wait(lambda: ready(2), 'floor endpoints', seconds=180)
    floor = {p['metadata']['uid']: proc(p) for p in (first, second)}
    assert pool.step() == 'floor'
    rpc(first, 'start', 1, 'admitted')
    assert pool.step() == 'floor'
    rpc(second, 'start', 2, 'admitted')
    wait(lambda: journal() == '1|0|1|f\n2|0|1|f', 'two floor captures')
    lose_reply('create', 'create')
    wait(lambda: ready(3), 'third endpoint', seconds=120)
    assert next(passes) == 'serving'
    target = extra()
    victim = proc(target)
    original = pool.listener(target)
    old_id = target['metadata']['uid']
    rpc(target, 'start', 3, 'admitted')
    wait(lambda: journal().endswith('3|0|1|f'), 'third open capture')
    before = rpc(second, 'read', 3)
    assert before.startswith('open:')
    assert inside(target, '/bin/cat', '/tmp/launches') == '/tmp/a.nix'
    print('2 -> 3: two busy floor listeners, three open attempts on the same PostgreSQL journal')
    managed.start(target)
    assert inside(target, '/bin/cat', '/tmp/launches').splitlines() == ['/tmp/a.nix', '/tmp/managed.nix']
    release(first)
    release(second)
    wait(lambda: journal() == '1|0|1|t\n2|0|1|t\n3|0|1|f', 'floor sealed')
    assert pool.step() == 'cooling'
    # One lost label/intent CAS. A fresh Pool also observes the recorded target.
    lose_reply('withdrawal', 'patch')
    wait(lambda: pool.routed() == set(floor), 'withdrawal did not propagate')
    managed.survivors(set(floor))
    withdrawn = extra()['metadata']
    assert withdrawn['labels'][ROUTE] == 'no' and json.loads(withdrawn['annotations'][INTENT])['pod'] == old_id
    lose_reply('busy drain', '--drain-listener')
    assert next(passes) == 'draining'
    assert proc(extra()) == victim and PROOF not in extra()['metadata']['annotations']
    rpc(target, 'start', 4, 'unavailable')
    assert '4|' not in journal()
    rpc(service, 'start', 4, 'admitted')
    wait(lambda: journal().endswith('4|0|1|t'), 'survivor did not finish')
    until('draining')
    print('Fence: busy Pod stayed alive, fresh Start refused there, Service completed it through a peer')
    release(target)
    wait(lambda: journal() == '\n'.join(f'{n}|0|1|t' for n in range(1, 5)), 'third capture sealed')
    until('draining')
    status = pool.listener(target)
    assert status['activeAttempts'] == [dict(invocation='101', attempt='0')] and status['drainReceipt'] is None
    managed.held(sealed=False)
    assert proc(extra()) == victim and PROOF not in extra()['metadata']['annotations']
    print('Managed 101: durable Begin without a report is still busy and charged after its peer attempt seals')
    inside(target, '/bin/touch', '/tmp/first')
    wait(lambda: pool.listener(target)['safeToRemove'], 'target not drained')
    managed.held(sealed=True)
    lose_reply('save proof', 'patch')
    meta = extra()['metadata']
    proof = meta['annotations'][PROOF]
    assert proof == f"listener-drained-v1:{pool.authority}:0:{original['listenerInstance']}"
    assert inside(target, '/bin/cat', '/tmp/launches').splitlines() == ['/tmp/a.nix', '/tmp/managed.nix']
    reject_delete(old_id, withdrawn['resourceVersion'], 'ResourceVersion')
    assert proc(extra()) == victim
    lose_reply('delete', 'delete')
    remaining = wait(lambda: ready(2), 'exact surge deletion')
    wait(lambda: gone(*victim), 'original CRI process still running')
    assert {p['metadata']['uid']: proc(p) for p in remaining} == floor
    assert next(passes) == 'floor'
    print('3 -> 2: exact listener removed, CRI process gone, both original floor processes still serving')
    managed.finish(remaining)
    evidence = journal()
    for p in remaining:
        rpc(p, 'start', 3, 'existing')
        assert rpc(p, 'read', 3) == before.replace('open:', 'sealed:')
    assert journal() == evidence
    assert sum(len(inside(p, '/bin/cat', '/tmp/launches').splitlines()) for p in remaining) == 3
    # A new demand cycle reuses the surge name, never the UID or process ID.
    for n, p in enumerate(remaining, 5):
        inside(p, '/bin/rm', '/tmp/released')
        rpc(p, 'start', n, 'admitted')
    until('growing')
    wait(lambda: ready(3), 'replacement endpoint')
    replacement = extra()
    uid = replacement['metadata']['uid']
    current = pool.listener(replacement)
    assert old_id != uid and current['listenerInstance'] != original['listenerInstance']
    reject_delete(old_id, replacement['metadata']['resourceVersion'], 'UID')
    try:
        pool.listener(replacement, original['listenerInstance'], drain=True)
    except subprocess.CalledProcessError as error:
        assert 'wrong evaluator listener instance' in error.stderr, error.stderr
    else:
        raise AssertionError('stale drain fenced replacement')
    assert extra()['metadata']['uid'] == uid and pool.listener(replacement) == current
    rpc(replacement, 'start', 7, 'admitted')
    for p in (*remaining, replacement):
        release(p)
    wait(lambda: journal() == '\n'.join(f'{n}|0|1|t' for n in range(1, 8)), 'all attempts sealed')
    until('withdrawn')
    until('fenced', ('waiting-routes',))
    until('receipted')
    until('deleting')
    assert {p['metadata']['uid']: proc(p) for p in wait(lambda: ready(2), 'final floor')} == floor
    print('2 -> 3 -> 2 again: stale UID and instance rejected, seven sealed attempts, stable exact replay')


binding, service = install()
pool = Pool(**binding)
controller = Uncertain(**binding)
passes = controller.passes(quiet_seconds=0, interval=0.1)
try:
    managed = Managed(pool, call, create, wait, psql, ip)
    try:
        cycle()
        managed.replay()
    finally:
        managed.close()
    from service_trial import service_trial
    service_trial(call, wait, journal, binding['authority'])
    from proxy_trial import proxy_trial
    proxy_trial(call, wait, journal, binding['authority'])
except Exception:
    print(call('kubectl', '-n', namespace, 'get', 'pods', '-o', 'wide'))
    print(call('kubectl', '-n', namespace, 'get', 'events', '--sort-by=.metadata.creationTimestamp')[-1800:])
    for p in pods():
        if p['status']['phase'] != 'Pending':
            print(call('kubectl', '-n', namespace, 'logs', p['metadata']['name'], '-c', 'evaluator', '--tail=10'))
    raise
