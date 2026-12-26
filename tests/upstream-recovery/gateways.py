import json
import socket
from urllib.request import urlopen

from postgres.evaluator_retirement import stop_evaluator_group
from postgres.fleet import Fleet, Services
from postgres.runtime import free_port, run, wait_for
from runner import SELECTION, unique_fields
from settlement import exact_evaluations, read_evidence


# H13: shared PostgreSQL test, candidate only. Neither
# gateway runs a reconciler. The driver advances the roster explicitly.
def gateway_lookup(fleet: Fleet, services: Services):
    install = fleet.install
    lab = fleet.lab
    import re
    from contextlib import closing
    from http.client import HTTPConnection
    from typing import NamedTuple

    class Intent(NamedTuple):
        lane: str
        rid: int
        token: str
        force: bool

        @property
        def base(self):
            return f'/api/v1/jobsets/demo/{self.lane}'

        @property
        def payload(self):
            return dict(triggerId=self.token, force=self.force)

        @property
        def label(self):
            return f'lookup-{self.lane}-{self.rid}'

    original = Intent('a', 1, 'lost/opaque-id', True)
    later = Intent('a', 2, 'later-id', False)
    # The same opaque token in another jobset identifies a different request.
    other = Intent('b', 1001, original.token, False)
    jobs = (original, later, other)
    epochs = {}

    def start(port):
        proc = lab.spawn([lab.paths['gateway'], str(fleet.cfg_files['gateway.json']), str(port)])

        def ready():
            assert proc.poll() is None
            try:
                with urlopen(f'http://127.0.0.1:{port}/api/v1/ready', timeout=2) as response:
                    return response.status == 200 and json.load(response)['ready'] is True
            except OSError:
                return False

        wait_for(ready, f'gateway on {port} did not become ready')
        return proc

    def post(conn, path, payload):
        conn.request('POST', path, json.dumps(payload).encode(),
                     {'Content-Type': 'application/json', 'Connection': 'close'})

    def exchange(port, path, payload=None, status=200, error=None):
        with closing(HTTPConnection('127.0.0.1', port, timeout=10)) as conn:
            if payload is None:
                conn.request('GET', path, headers={'Connection': 'close'})
            else:
                post(conn, path, payload)
            with conn.getresponse() as response:
                body = json.load(response, object_pairs_hook=unique_fields)
                assert response.status == status, (port, path, response.status, body)
                if error:
                    assert set(body) == {'code', 'error'} and body['code'] == error, body
                return body

    def registered(job):
        # Independent oracle only. No history search or .latest in recovery.
        row = lab.read_rows('source_' + job.lane, f"""
            SELECT json_build_array(convert_from(scope,'UTF8')::json, convert_from(trigger_id,'UTF8'),
                convert_from(submission,'UTF8')::json, convert_from(binding,'UTF8')::json->'producer'->'historyEpoch',
                convert_from(binding,'UTF8')::json->'producer'->'authority')
            FROM hydra_jobset_run_registry.runs WHERE invocation={job.rid}""")
        if not row:
            return None
        scope, token, force, epoch, authority = json.loads(row)
        assert scope == ['demo', job.lane] and token == job.token and force is job.force, row
        assert authority == install.authorities[0] and isinstance(epoch, str) and re.fullmatch(r'2[0-9]{1,39}', epoch), row
        return epoch

    def receipt(job, body, replayed=True):
        expected = dict(accepted=True, durable=True, runId=job.rid, replayed=replayed, epoch=epochs[job])
        # JSON equality must distinguish runId=1 from true and false from 0.
        assert json.dumps(body, sort_keys=True) == json.dumps(expected, sort_keys=True), (body, expected)
        return body

    def lookup(port, job):
        return receipt(job, exchange(port, job.base + '/trigger/lookup', job.payload))

    def frozen():
        # No visits in these windows. Include the allocator and roster cursors
        # in addition to all registrations, reports, grants and child bindings.
        return read_evidence(lab.read_rows), [(
            lab.read_rows('source_' + lane, 'SELECT last_value,is_called,lower_bound,upper_bound,manifest '
                      'FROM hydra_jobset_run_registry.invocations CROSS JOIN hydra_jobset_run_registry.allocation'),
            lab.read_rows('ledger_' + lane, 'SELECT revision,marker FROM hydra_resource_reserved.trigger_cursor')
        ) for lane in 'ab']

    def prepare(job):
        (lab.work / f'{job.lane}.nix').write_text(job.label)
        (lab.work / f'{job.lane}.nix.done').touch()

    def visit(lane):
        run([fleet.reconciler, '--visit-roster', str(fleet.cfg_files[f'reconcile-{lane}.json'])])

    def deliver(job):
        def settled():
            visit(job.lane)
            return (lab.read_rows('ledger_' + job.lane, 'SELECT state FROM hydra_resource_reserved.recoverable_requests '
                              f'WHERE request_id={job.rid}').strip() == 'succeeded'
                    and lab.read_rows('managed', 'SELECT count(*) FROM hydra_realization_registration.bindings '
                                  f'WHERE invocation={job.rid}').strip() == '1')
        wait_for(settled, f'no settlement and delivery for {job.label}')

    peer_port = free_port()
    peer = start(peer_port)
    prepare(original)
    # Send the full request, but never read even the status line. Wait for a
    # separate PostgreSQL connection to see the committed intent before SIGKILL.
    with closing(HTTPConnection('127.0.0.1', fleet.gw_port, timeout=10)) as lost:
        post(lost, original.base + '/trigger', original.payload)
        epochs[original] = wait_for(lambda: registered(original), 'trigger did not commit')
        assert services.gateway.poll() is None and peer.poll() is None
        services.gateway.kill()
        assert services.gateway.wait(timeout=10) == -9

    before = frozen()
    assert not before[0]['children'] and not before[0]['builds']
    assert all(not data['attempts'] and not data['ledger'] for data in before[0]['lanes'].values())
    recovered = lookup(peer_port, original)
    exchange(peer_port, other.base + '/trigger/lookup', original.payload, 404, 'unknown_trigger')
    assert frozen() == before, 'lookup changed the registration or started work'

    # No replay yet. Finish the original before changing A's source so an
    # accidental read of its latest run would return a different derivation.
    deliver(original)
    first = read_evidence(lab.read_rows)
    assert first['lanes']['a']['runs'] == before[0]['lanes']['a']['runs']
    for job in (later, other):
        prepare(job)
        accepted = exchange(peer_port, job.base + '/trigger', job.payload, 202)
        epoch = registered(job)
        assert epoch and epoch not in epochs.values()
        epochs[job] = epoch
        receipt(job, accepted, replayed=False)
        deliver(job)

    settled, cursors = frozen()
    selected, holds = exact_evaluations(settled, {j.rid: (j.lane, j.token) for j in jobs}, None,
                                        shared=True, prefixes='ab', prefix='prefix')
    assert not holds and not settled['builds']
    assert sum(len(data['ledger']) for data in settled['lanes'].values()) == len(jobs)
    assert selected == {j.rid: '/nix/store/' + '1' * 32 + f'-fleet-{j.label}.drv' for j in jobs}
    for name, rows in first['lanes']['a'].items():
        assert all(row in settled['lanes']['a'][name] for row in rows), name
    assert len(first['children']) == 1 and first['children'][0] in settled['children']

    def history(port, job, handle, *, offline=False):
        body = exchange(port, f"{job.base}/runs/{handle['epoch']}/{handle['runId']}")
        assert (body['project'], body['name'], body['epoch']) == ('demo', job.lane, handle['epoch'])
        state = body['run']
        assert type(state['id']) is int and state['id'] == handle['runId'] and body['selections'] == [SELECTION]
        [build] = state['builds']
        assert state['evaluation']['status'] == 'succeeded' and state['status'] == build['status'] == 'pending'
        assert build['selection'] == SELECTION and build['derivationPath'] == selected[job.rid]
        assert not build.get('reportedPath')
        fallback = 'Evaluator journal offline; terminal status read from evaluator ledger'
        assert (state.get('message') == fallback) is offline, (job, offline, state)

    def refusals(port):
        path = original.base + '/trigger/lookup'
        payload = original.payload
        conflict = payload | {'force': False}
        exchange(port, path, conflict, 409, 'trigger_conflict')
        exchange(port, other.base + '/trigger/lookup', payload, 409, 'trigger_conflict')
        exchange(port, original.base + '/trigger', conflict, 409, 'trigger_conflict')
        exchange(port, path, dict(triggerId='absent', force=True), 404, 'unknown_trigger')
        exchange(port, other.base + '/trigger/lookup', later.payload, 404, 'unknown_trigger')
        exchange(port, '/api/v1/jobsets/foreign/a/trigger/lookup', payload, 404, 'unknown_jobset')
        for invalid in ({}, dict(triggerId='  '), payload | {'epoch': epochs[original]}, payload | {'runId': 1}):
            exchange(port, path, invalid, 400, 'invalid_trigger_id')
        for value in ('true', None):
            exchange(port, path, payload | {'force': value}, 400, 'invalid_force')
        exchange(port, path, payload | {'extra': True}, 400, 'invalid_trigger_lookup')
        exchange(port, f'{original.base}/runs/{epochs[later]}/{original.rid}', None, 404, 'unknown_run')

    def check_gateway(port):
        for job in jobs:
            history(port, job, lookup(port, job))
        receipt(original, exchange(port, original.base + '/trigger/lookup', dict(triggerId=original.token)))
        refusals(port)
        assert frozen() == (settled, cursors), 'restart, lookup, history or refusal changed durable evidence'
        for job in jobs:
            receipt(job, exchange(port, job.base + '/trigger', job.payload, 202))
        assert frozen() == (settled, cursors), 'replay changed durable evidence'

    # Check the saved handle and a fresh lookup after both histories have
    # advanced. The survivor must also replay while the original is down.
    history(peer_port, original, recovered)
    check_gateway(peer_port)
    replacement = start(fleet.gw_port)
    check_gateway(fleet.gw_port)
    history(peer_port, original, recovered)
    assert frozen() == (settled, cursors)

    # The same success status can come from two different sources. Stop
    # only the shared primary after settlement. The separate recovery
    # journal must not start producing just to answer a historical read.
    def read_all(*, offline):
        for port in (peer_port, fleet.gw_port):
            for job in jobs:
                history(port, job, lookup(port, job), offline=offline)
        assert frozen() == (settled, cursors), 'journal outage or return changed durable evidence'

    assert services.eval_b.poll() is None
    stop_evaluator_group(fleet, services.eval_a, 'a')
    read_all(offline=True)
    returning = lab.spawn(services.eval_a.args, env=lab.evaluator_env)

    def listening():
        assert returning.poll() is None
        with socket.socket() as sock:
            return sock.connect_ex(('127.0.0.1', install.eval_ports[0])) == 0

    wait_for(listening, 'shared journal listener did not return')
    read_all(offline=False)
    assert services.eval_b.poll() is None and returning.poll() is None
    print('H13: six exact ledger fallbacks during primary outage, six live reads after restart; '
          'lookup, journal, grants, child bindings and cursors unchanged.', flush=True)

    for _ in range(2):
        for lane in 'ab':
            visit(lane)
    assert read_evidence(lab.read_rows) == settled
    assert peer.poll() is None and replacement.poll() is None
    live = lab.observe()
    assert live == install.initial_state and lab.nix_cfg('installation', dict(install.desired, live=live, saved=install.record)) == install.record
    print('H13: unread reply and gateway loss, exact peer lookup, intervening work and restart; '
          'both gateways read and replayed three handles with unchanged evidence. Force conflicts, '
          'malformed and foreign lookups refused. Three deliveries, no evaluator holds or builds run.', flush=True)
