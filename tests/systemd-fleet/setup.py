"""One test invocation: machine bindings, changing routes and evidence from the real guests."""

import json
import shlex
import tempfile
from datetime import timedelta

from artifacts import RecoveryBook
from bootstrap import Storage
from fixture import Inputs, Machines
from patroni import live_writer
from runner import DemoRun
from settlement import unique_by

DIRECTORY = "/run/hydra-fleet"
SOURCES = f"{DIRECTORY}/sources"
SCHEDULER = "hydra-scheduler-postgres"
RECONCILER = "hydra-evaluation-reconciler-postgres"
BUSY = "pgrep -fx '/nix/store/[^ ]*/bin/sleep 75'"

# The VM channel is the out-of-band trust root for the test, not a substitute
# for SSH transport between the operator and the application machines.
STATE_DIR = "/root/operator"
OPERATOR_CMD = f"hydra-static-operator {STATE_DIR} "


class Fleet:
    # Populated by the installation and workload phases. No credentials,
    # mutable collections or QEMU handles are shared across test invocations.
    ca_pem: str
    cache_pub: str
    staging_pub: str
    receipts: dict
    recoveries: RecoveryBook
    jobs: dict[str, str]
    drvs: dict[str, str]
    outputs: dict[str, str]
    configs: dict[str, dict]
    actors: dict[str, str]
    runs: dict[str, DemoRun]

    def __init__(self, inputs: Inputs, machines: Machines):
        self.machines = machines
        self.capacity = inputs.flags['capacity']
        self.full_roster = inputs.flags['full_roster']
        self.boundaries = inputs.flags['boundaries']
        self.lose_peer = inputs.flags['lose_peer']
        patroni = inputs.flags['patroni']

        data = inputs.data
        self.failure = data.get('failure')
        if self.full_roster:
            assert patroni and inputs.flags['shared_evaluation'] and not self.capacity
            assert self.failure is None and not self.boundaries and not self.lose_peer
        self.endpoints = data['endpoints']
        self.slots = data['slots']
        self.ssm_ids = data['ssm_ids']
        self.staging_url = data['staging_url']
        self.staging_port = data['staging_port']
        self.receiver_password = data['receiver_password']
        self.receiver_databases = data['receiver_databases']
        self.iets = inputs.paths['iets']
        self.parallel_iets = inputs.paths['parallel_iets']
        self.evaluation_args = data['evaluation_args']
        self.legacy_args = data['legacy_args']
        self.queue = data['queue']
        self.observer_grants = data['observer_grants']
        self.audit_grants = data['audit_grants']
        self.retirement_grants = data['retirement_grants']
        self.delivery_grants = data['delivery_grants']

        nodes = machines.nodes
        self.admin = nodes['admin']
        self.receiver = nodes['receiver']
        self.infra = nodes['infra']
        self.control, self.peer = nodes['control'], nodes['peer']
        self.evaluator1, self.evaluator2 = nodes['evaluator1'], nodes['evaluator2']
        self.worker1, self.worker2 = nodes['worker1'], nodes['worker2']
        self.db_addresses = data['db_addresses']
        self.db_nodes = {name: nodes[name] for name in ('db1', 'db2', 'db3')} if patroni else {}

        self.lanes = ['a', 'b']
        pooled = self.capacity or self.full_roster
        self.floor = (self.control, self.peer)
        self.controls = self.floor + ((nodes['spare'],) if pooled else ())
        # One provisioning host per journal; every listener serves its own
        # physical journal even when both jobsets initially select journal_a.
        self.evaluators = {'a': self.evaluator1, 'b': self.evaluator2}
        self.listeners = list(self.evaluators.items())
        if pooled:
            self.listeners.extend([('a', nodes['evaluator3']), ('b', nodes['evaluator4'])])
        self.hosts = {vm.name: vm for vm in (self.worker1, self.worker2)}
        routes = self.endpoints['workers']
        self.worker_ports = {route['host']: route['port'] for route in routes.values()}
        self.workers = [(self.hosts[route['host']], self.slots[name]['claimant']) for name, route in routes.items()]
        self.applications = (*self.controls, *(vm for _, vm in self.listeners), *self.hosts.values())

        # These roles change during the drill. Bound gateway and DBA calls
        # must follow the current host, even on previously created DemoRuns.
        self.primary, self.backup = self.control, self.peer
        self.active = self.primary
        self.writer_node = self.infra

        self.garage_bucket = data['garage_bucket']
        self.cache = dict(
            cacheBucket=self.garage_bucket,
            region=data['garage_region'],
            cacheEndpoint=f"http://infra:{data['garage_port']}",
            compression='none',
        )
        self.storage = Storage(
            infra=self.infra,
            garage_port=data['garage_port'],
            rds_host=data['rds_host'],
            tls_ca=inputs.paths['tls_ca'],
            bootstrap_sql=data['bootstrap_sql'],
            admin_pw=data['admin_pw'],
            ctrl_pw=data['ctrl_pw'],
            work_pw=data['work_pw'],
            eval_a_pw=data['eval_a_pw'],
            eval_b_pw=data['eval_b_pw'],
        )

    def live_writer(self, probe, excluded=None):
        return live_writer(probe, excluded, db_nodes=self.db_nodes, db_addresses=self.db_addresses)

    # The single-server test uses peer auth. In the Patroni variant only the
    # out-of-band test assertions and explicit DBA steps use the local socket.
    def dba(self, command):
        if self.db_nodes:
            return self.writer_node.succeed(f"PGHOST=/var/lib/patroni PGUSER=postgres {command}")
        return self.infra.succeed("su - postgres -c " + shlex.quote(command))

    def dba_sql(self, sql):
        return self.dba("psql -Xq -v ON_ERROR_STOP=1 <<'SQL'\n" + sql + "\nSQL")

    def read_release_rows(self, db, query):
        return self.dba(f'psql -XqAtw -v ON_ERROR_STOP=1 -d {db} -c {shlex.quote(query)}')

    def gateway(self, path, payload):
        return request_from(self.active, path, payload)

    def deliver(self, path, records):
        if isinstance(records, list):
            assert 0 < len(records) <= self.queue['batchSize']
        return json.loads(self.active.succeed(shlex.join(["deliver", path, json.dumps(records)])))

    def mixed_delivery(self, path, payload):
        # Lane A enters directly, lane B via the Lambda code. Reads and the
        # post-failover replay are always against the exact direct HTTP API.
        if path.endswith("/b/trigger"):
            return self.deliver(path, record(payload))
        return self.gateway(path, payload)

    def deliver_batch(self, path, records, run_id, *, replay=True):
        trace = self.deliver(path, records)
        outcomes = unique_by(trace['outcomes'], lambda r: r[0])
        assert sorted(outcomes) == sorted(r['messageId'] for r in records)
        expected = set()
        for mid, kind, detail in outcomes.values():
            if mid == 'invalid':
                assert kind == 'ValueError' and detail is None
            elif mid == 'conflict':
                assert (kind, detail) == ('HTTPError', 409), (kind, detail)
            else:
                assert kind == 'receipt' and detail['durable'] is True and detail['accepted'] is True
                assert detail['runId'] == run_id and detail['replayed'] is replay, detail
                continue
            expected.add(mid)
        response = trace['response']
        assert set(response) == {'batchItemFailures'}
        failed = response['batchItemFailures']
        # Order is not semantic, but duplicate and unknown message IDs are errors.
        assert all(set(row) == {'itemIdentifier'} for row in failed)
        assert sorted(row['itemIdentifier'] for row in failed) == sorted(expected), response
        return {row['itemIdentifier'] for row in failed}

    def queued_trigger(self):
        # Local poller model, real Lambda handler and real gateway. Only this
        # ordinary run targets the disabled grouped preview's demo/a route.
        path = '/api/v1/jobsets/demo/a/trigger'
        payload = {'triggerId': 'probe-a', 'force': True}
        bad = {'messageId': 'invalid', 'body': '{}'}
        accepted = record(payload)
        conflict = dict(record(dict(payload, force=False)), messageId='conflict')
        batch = [bad, accepted, conflict]
        assert len(batch) == self.queue['batchSize'] and self.queue['maxReceiveCount'] > 2
        assert self.gateway('/api/v1/jobsets/demo/a/runs', None)['runs'] == []
        self.deliver_batch(path, batch, 1, replay=False)
        # Discard the entire first handler result at the queue boundary. A
        # direct retry has to find the accepted run before reconciliation.
        registered = DemoRun(self.gateway, 'a', payload['triggerId'], force=True, expect_replay=True)
        identity = (registered.epoch, registered.run_id)
        sender = self.active

        def redrive():
            assert self.active != sender
            # Only an acknowledged batch response can drop successes. Retry
            # exactly the returned message IDs to the configured receive limit.
            pending = batch.copy()
            counts = {row['messageId']: 1 for row in pending}
            for _ in range(1, self.queue['maxReceiveCount']):
                for row in pending:
                    counts[row['messageId']] += 1
                rejected = self.deliver_batch(path, pending, registered.run_id)
                pending = [row for row in pending if row['messageId'] in rejected]
            limit = self.queue['maxReceiveCount']
            assert counts == {'delivery-1': 2, 'invalid': limit, 'conflict': limit}, counts
            assert pending == [bad, conflict]
            # Simulated dead letters: a repeat cannot fix a conflict. Only an
            # explicitly corrected intent may be retried, not a fresh trigger ID.
            self.deliver_batch(path, pending, registered.run_id)
            corrected = dict(accepted, messageId='corrected')
            assert not self.deliver_batch(path, [corrected], registered.run_id)
            registered.replay()
            assert (registered.epoch, registered.run_id) == identity
            print('Queue model: lost first handler result, receive counts', counts, 'epoch and run', identity, flush=True)

        return registered, redrive

    def render(self, function, **args):
        write(self.active, "args", args)
        return json.loads(self.active.succeed(f"render {function}"))

    def plan(self, phase, **args):
        write(self.active, "args", args)
        return json.loads(self.active.succeed(f"hydra-fleet-plan {phase} < /tmp/args.json"))

    def observe(self):
        return json.loads(self.dba("observe-fleet"))

    def register(self, vm, actor, *, advertise=False):
        claimant = self.configs[vm.name]['claimant']
        flag = '' if advertise else ' --no-advertise'
        return f'timeout 60 {SCHEDULER} register-managed-host-group {DIRECTORY}/host-group.json {claimant} {actor}{flag} --once'

    def registered(self, host, vm, actor, *, advertise=False, reopened=True):
        response = json.loads(host.succeed(self.register(vm, actor, advertise=advertise)))
        cfg = self.configs[vm.name]
        assert response['status'] == 'registered' and response['elected'] is True, response
        assert str(response['claimant']) == str(cfg['claimant']) and response['admitted'] == actor, response
        assert response['pool'] == cfg['pool'] and response['history'] == cfg['history'], response
        assert response['reopened'] is reopened and response['directoryUpdated'] is advertise, response
        assert int(response['directoryRevision']) == (2 if advertise else 0), response

    def policy(self, controllers, drain=(), *, reopen=False):
        cfg = self.render("hostGroupConfig", receipt=self.receipts["a"], drain=list(drain), allowReopen=reopen)
        for host in controllers:
            write(host, "host-group", cfg, DIRECTORY)

    def members(self, report):
        ms = report["members"]
        assert len(ms) == len(self.workers) and {m["host"] for m in ms} == set(self.hosts), report
        assert all(str(m["claimant"]) == str(self.configs[m["host"]]["claimant"]) for m in ms), report
        return {m["host"]: m for m in ms}

    def inspect_report(self):
        raw = self.active.succeed(f"timeout 40 {SCHEDULER} inspect-managed-host-group {DIRECTORY}/host-group.json")
        return json.loads(raw)

    def inspect_group(self):
        return self.members(self.inspect_report())

    def reconcile(self):
        # The packaged controller runs under its actual systemd account. No
        # background timers are enabled during explicit one-shot policy changes.
        self.active.succeed("systemctl start hydra-host-group")
        raw = self.active.succeed("cat /run/host-pass.json")
        result = json.loads(raw)
        assert result["elected"] is True, result
        return self.members(result)

    def invocation(self, vm):
        vm.wait_for_open_port(self.worker_ports[vm.name], timeout=timedelta(seconds=45))
        actor = vm.succeed("systemctl show hydra-worker -p InvocationID --value").strip()
        assert len(actor) == 32
        return actor

    def launch_rows(self, condition):
        sql = (
            "SELECT g.request_id,g.generation,g.assignment,g.claimant,s.held,l.state,"
            "convert_from(l.instance,'UTF8'),convert_from(l.quiet_evidence,'UTF8') "
            "FROM hydra_resource_reserved.recoverable_grants g "
            "JOIN hydra_resource_reserved.slot_grants s USING(request_id,generation,operation) "
            "LEFT JOIN hydra_resource_reserved.launches l USING(request_id,generation,assignment) "
            f"WHERE {condition} ORDER BY g.assignment"
        )
        cmd = "psql -XAt -d managed -c " + shlex.quote(sql)
        return [row.split("|") for row in self.dba(cmd).splitlines()]

    def narinfo(self, job):
        return self.drvs[job].split('/')[-1].split('-')[0] + '.narinfo'


def request_from(host, path, payload):
    data = "" if payload is None else "--json " + shlex.quote(json.dumps(payload))
    return json.loads(host.succeed(f"curl -fsS --max-time 10 {data} http://localhost:8080{path}"))


def record(payload):
    return {"messageId": "delivery-1", "body": json.dumps(payload)}


def write(machine, file, value, location="/tmp"):
    machine.succeed(f"echo {shlex.quote(json.dumps(value))} > {location}/{file}.json")


def secret(machine, name, value, path=DIRECTORY):
    # Use the test driver's transfer channel, never print key material.
    with tempfile.NamedTemporaryFile(mode="w") as f:
        f.write(value)
        f.flush()
        machine.copy_from_host(f.name, f"{path}/{name}")
    machine.succeed(f"chmod 0600 {path}/{name}")


def install(vm, phase, files, *, reject=False, reason=None):
    path = f"/run/incoming-{phase}"
    vm.succeed(f"install -d -m 0700 {path}")
    for name, value in files.items():
        secret(vm, name, value if isinstance(value, str) else json.dumps(value), path)
    command = f"hydra-fleet-install {phase} {path}"
    try:
        if reject:
            output = vm.fail(command + " 2>&1")
            if reason is not None:
                assert reason in output, output
        else:
            status, output = vm.execute(command)
            if status:
                print(vm.succeed("journalctl -u 'hydra-fleet-*' -o cat --no-pager | tail -40"))
                raise AssertionError(output)
    finally:
        vm.succeed(f"rm -r {path}")


def serving(m, actor):
    return m["action"] == "keepServing" and m["directoryMatches"] and m["live"] == m["admitted"] == m["directoryWorker"] == actor


def held(m, actor):
    assert m["held"] and m["admitted"] == actor and m["action"] == "keepHeld", m
    assert "closed" not in m, m  # Only a closeIdle action may report a close attempt.


def staged(server, path, *, status=200, client=None):
    # nginx combined log: match the exact URL, response and, where known,
    # worker address. Never count the proxy's cache-info probes as imports.
    log = '/var/log/nginx/staging.log'
    server.succeed(f'test -f {log}')
    command = f"grep -F 'GET /{path} HTTP/' {log} | grep -F ' {status} '"
    if client is not None:
        ip = server.succeed(f"getent ahostsv4 {client.name} | head -1 | cut -d' ' -f1").strip()
        assert ip and ip != '127.0.0.1'
        command += f" | grep -F '{ip} '"
    return command
