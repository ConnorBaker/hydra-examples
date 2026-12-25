"""A real managed grant on the disposable Pod. Only the producer is synthetic.

Keep the managed endpoint and policy fixed throughout. A second test Service
steers the initial Start to that Pod, then follows the ordinary listener pool.
All lifecycle operations still use the process-specific loopback endpoint.
"""
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess

from evaluator_surge import PORT, ROLE
import settlement as audit


TOKEN = 'charged-surge'
BASE = '/api/v1/jobsets/demo/a'
SOURCE = '/tmp/managed.nix'
SELECTION = {'name': ['ci', 'job'], 'output': 'out'}
DRV = '/nix/store/' + '1' * 32 + '-surge.drv'
ENDPOINT = 'charged-evaluation'


class Managed:
    def __init__(self, pool, call, create, wait, psql, ip):
        self.pool, self.call, self.create, self.wait = pool, call, create, wait
        self.psql, self.gateway = psql, None
        self.service_file = '/run/control.pg'
        path = Path(self.service_file)
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(''.join(
            f'[{db}]\nhost=rds.hydra.internal\nhostaddr={ip}\nport=5432\n'
            f'sslmode=verify-full\nsslrootcert=/run/postgres/ca.pem\ndbname={db}\n'
            'user=control\npassword=guest-control-only\n'
            for db in ('source_a', 'ledger_a', 'managed')))
        self.env = os.environ | {'PGSERVICEFILE': self.service_file}

    def routes(self, ids):
        rows = self.pool.get('endpointslices', '-l', f'kubernetes.io/service-name={ENDPOINT}')['items']
        return {e['targetRef']['uid'] for row in rows for e in (row['endpoints'] or [])
                if e['conditions'].get('ready') is True} == ids

    def survivors(self, floor):
        self.wait(lambda: self.routes(floor), 'managed endpoint must point only at the two survivors')

    def request(self, suffix, status=200):
        client = HTTPConnection('127.0.0.1', 18080, timeout=10)
        try:
            if suffix.startswith('/trigger'):
                client.request('POST', BASE + suffix, json.dumps(dict(triggerId=TOKEN, force=True)),
                               {'Content-Type': 'application/json'})
            else:
                client.request('GET', BASE + suffix)
            with client.getresponse() as reply:
                body = json.load(reply)
                assert reply.status == status, (reply.status, body)
                return body
        finally:
            client.close()

    def query(self, db, sql):
        text = self.call('psql', '-XAtw', '-v', 'ON_ERROR_STOP=1', '-d', 'service=' + db, '-c', sql, env=self.env)
        return [json.loads(line) for line in text.splitlines()]

    def attempts(self):
        # The whole remainder of this same physical journal is checked by
        # exercise.journal(). No other managed invocation or retry is valid.
        return [row for row in map(json.loads, self.psql(audit._ATTEMPTS).splitlines()) if row[0] >= 101]

    def snapshot(self):
        return dict(attempts=self.attempts(), runs=self.query('source_a', audit._REGISTRATIONS),
                    ledger=self.query('ledger_a', audit._LEDGER), children=self.query('managed', audit._CHILDREN),
                    builds=self.query('managed', audit._BUILDS))

    def start(self, target):
        svc = self.create(dict(apiVersion='v1', kind='Service',
                               metadata=dict(name=ENDPOINT, namespace=self.pool.namespace),
                               spec=dict(selector=self.pool.selector | {ROLE: 'surge'}, ports=[dict(port=PORT)])))
        self.wait(lambda: self.routes({target['metadata']['uid']}), 'exclusive managed endpoint')
        host = svc['spec']['clusterIP']
        model = json.loads(Path(os.environ['MODEL']).read_text())
        model['host'] = host
        model['rule']['authority'] = self.pool.authority
        model['invocationRange']['ranges'][0]['first'] = 101
        Path('/run/setup.json').write_text(json.dumps(model))
        receipt = json.loads(self.call(os.environ['SETUP'], '/run/setup.json', env=self.env))
        assert receipt['host'] == host and receipt['port'] == PORT
        config = '/run/receipt.json'
        Path(config).write_text(json.dumps(receipt | dict(trustDirectSuccess=True)))
        self.visit = (os.environ['RECONCILER'], '--visit-roster', config)
        self.call(os.environ['RECONCILER'], '--install-roster', config, env=self.env)
        job = dict(project='demo', name='a', source=SOURCE, evaluationArgs=[], selections=[SELECTION])
        remote = dict(managedWarmQueue=receipt['managedWarmQueue'],
                      registry=dict(backend='postgres', executable=shutil.which('psql'), postgres=model['source']),
                      evaluator=dict(host=host, port=PORT, authority=self.pool.authority, iets='/bin/report-producer'),
                      profiles=[dict(project='demo', jobset='a', profile='lane-a')])
        Path('/run/gateway.json').write_text(json.dumps(dict(groupedManaged=True, reserveWhileCold=True,
                                                             remote=remote, jobsets=[job])))
        self.gateway = subprocess.Popen([os.environ['GATEWAY'], '/run/gateway.json', '18080'], env=self.env)

        def ready():
            assert self.gateway.poll() is None
            try:
                with closing(HTTPConnection('127.0.0.1', 18080, timeout=3)) as client:
                    client.request('GET', '/api/v1/ready')
                    with client.getresponse() as reply:
                        return reply.status == 200 and json.load(reply)['ready'] is True
            except OSError:
                return False

        self.wait(ready, 'managed gateway readiness')
        accepted = self.request('/trigger', 202)
        self.epoch = accepted['epoch']
        assert self.epoch and accepted == dict(accepted=True, durable=True, runId=101, epoch=self.epoch, replayed=False)
        result = self.call(*self.visit, env=self.env)
        assert result.startswith('invocation 101 advanced'), result
        self.wait(lambda: self.attempts(), 'no managed Begin')
        self.held(sealed=False)
        report = self.pool.listener(target)
        assert sorted((int(x['invocation']), int(x['attempt'])) for x in report['activeAttempts']) == [(3, 0), (101, 0)]
        # Do not change the gateway, service IP, rule, authority or roster.
        self.pool.command('patch', 'service', ENDPOINT, '--type=json', '-p', json.dumps([
            {'op': 'test', 'path': '/metadata/uid', 'value': svc['metadata']['uid']},
            {'op': 'remove', 'path': '/spec/selector/' + ROLE.replace('/', '~1')}]), '-o', 'json')

    def held(self, *, sealed):
        snap = self.snapshot()
        [attempt], [run], [grant] = snap['attempts'], snap['runs'], snap['ledger']
        assert run[:2] == [101, TOKEN] and grant[:7] == [101, 0, 'pending', 3, 3, 0, True], grant[:11]
        assert attempt[:4] == [101, 0, False, int(sealed)] and attempt[7] == self.pool.authority, attempt[:4]
        assert attempt[4] == (b'"completed"'.hex() if sealed else None) and len(attempt[5]) == int(sealed)
        assert not snap['children'] and not snap['builds']
        audit.exact_producer(grant, run, attempt[6], attempt[7])
        if sealed:
            if hasattr(self, 'sealed'):
                assert self.sealed == snap
            self.sealed = snap

    def finish(self, floor):
        self.survivors({pod['metadata']['uid'] for pod in floor})
        self.held(sealed=True)  # Even confirmed process exit isn't release authority.

        [attempt] = self.sealed['attempts']
        [[ordinal, raw]] = attempt[5]
        assert ordinal == 0
        for pod in floor:
            evidence = self.call('probe', pod['status']['podIP'], self.pool.authority,
                                 'read-managed', 'lane-a', '101', '/bin/report-producer')
            assert evidence == attempt[6] + ':' + raw, 'survivor returned a different source or report'

        def delivered():
            self.call(*self.visit, env=self.env)
            return self.query('managed', audit._CHILDREN)

        self.wait(delivered, 'managed selection not delivered by surviving listeners')
        self.final = self.snapshot()
        [child], [grant], [run], [attempt] = (self.final[k] for k in ('children', 'ledger', 'runs', 'attempts'))
        assert self.final['attempts'] == self.sealed['attempts'] and self.final['runs'] == self.sealed['runs']
        assert not self.final['builds'] and grant[:8] == [101, 0, 'succeeded', 3, 3, 0, False, 1], grant[:11]
        assert grant[8:10] in ([None, None], [1, attempt[4]]) and grant[10] is False
        assert grant[11] == self.sealed['ledger'][0][11]
        assert child[1:6] == [101, 0, 0, ['ci', 'job'], 'out']
        [[ordinal, raw]] = attempt[5]
        assert ordinal == 0 and grant[-1] == [[0, ['ci', 'job'], raw]]
        assert json.loads(bytes.fromhex(raw))['drvPath'] == DRV
        audit.exact_producer(grant, run, attempt[6], attempt[7])
        audit.exact_citation(child, grant, grant, bytes.fromhex(raw), attempt[6], attempt[7])
        self.replay()
        print('Managed 101: one exact child after Pod exit, operation 3 released, historical read and replay unchanged')

    def replay(self):
        expected = dict(accepted=True, durable=True, runId=101, epoch=self.epoch, replayed=True)
        assert self.request('/trigger/lookup') == expected and self.request('/trigger', 202) == expected
        self.call(*self.visit, env=self.env)
        result = self.request(f'/runs/{self.epoch}/101')
        assert (result['project'], result['name'], result['epoch']) == ('demo', 'a', self.epoch)
        run = result['run']
        assert run['id'] == 101 and run['evaluation']['status'] == 'succeeded'
        assert run.get('message') != 'Evaluator journal offline; terminal status read from evaluator ledger'
        [build] = run['builds']
        assert build['status'] == 'pending' and build['derivationPath'] == DRV and build['selection'] == SELECTION
        assert self.snapshot() == self.final

    def close(self):
        if self.gateway is not None:
            self.gateway.terminate()
            self.gateway.wait(timeout=8)
