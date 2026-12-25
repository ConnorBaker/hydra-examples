controls = (control, peer)
primary, backup = controls
evaluators = {"a": evaluator1, "b": evaluator2}
active = primary
directory = "/run/hydra-fleet"
cache = dict(cacheBucket=GARAGE_BUCKET, region=GARAGE_REGION,
             cacheEndpoint=f"http://infra:{GARAGE_PORT}", compression="none")
hosts = {vm.name: vm for vm in (worker1, worker2)}
worker_ports = {route["host"]: route["port"] for route in endpoints["workers"].values()}
workers = [(hosts[route["host"]], slots[name]["claimant"]) for name, route in endpoints["workers"].items()]
lanes = ["a", "b"]
scheduler = "hydra-scheduler-postgres"
reconciler = "hydra-evaluation-reconciler-postgres"


def request_from(host, path, payload):
    data = "" if payload is None else "--json " + shlex.quote(json.dumps(payload))
    return json.loads(host.succeed(f"curl -fsS --max-time 10 {data} http://localhost:8080{path}"))


def gateway(path, payload):
    return request_from(active, path, payload)


def deliver(path, records):
    if isinstance(records, list):
        assert 0 < len(records) <= QUEUE['batchSize']
    return json.loads(active.succeed(shlex.join(["deliver", path, json.dumps(records)])))


def record(payload):
    return {"messageId": "delivery-1", "body": json.dumps(payload)}


def mixed_delivery(path, payload):
    # Lane A enters directly, lane B via the Lambda code. Reads and the
    # post-failover replay are always against the exact direct HTTP API.
    if path.endswith("/b/trigger"):
        return deliver(path, record(payload))
    return gateway(path, payload)


def deliver_batch(path, records, run_id, *, replay=True):
    trace = deliver(path, records)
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


def queued_trigger():
    # Local poller model, real Lambda handler and real gateway. Only this
    # ordinary run targets the disabled grouped preview's demo/a route.
    path = '/api/v1/jobsets/demo/a/trigger'
    payload = {'triggerId': 'probe-a', 'force': True}
    bad = {'messageId': 'invalid', 'body': '{}'}
    accepted = record(payload)
    conflict = dict(record(dict(payload, force=False)), messageId='conflict')
    batch = [bad, accepted, conflict]
    assert len(batch) == QUEUE['batchSize'] and QUEUE['maxReceiveCount'] > 2
    assert gateway('/api/v1/jobsets/demo/a/runs', None)['runs'] == []
    deliver_batch(path, batch, 1, replay=False)
    # Discard the entire first handler result at the queue boundary. A
    # direct retry has to find the accepted run before reconciliation.
    registered = DemoRun(gateway, 'a', payload['triggerId'], force=True, expect_replay=True)
    identity = (registered.epoch, registered.run_id)
    sender = active

    def redrive():
        assert active != sender
        # Only an acknowledged batch response can drop successes. Retry
        # exactly the returned message IDs to the configured receive limit.
        pending = batch.copy()
        counts = {row['messageId']: 1 for row in pending}
        for _ in range(1, QUEUE['maxReceiveCount']):
            for row in pending:
                counts[row['messageId']] += 1
            rejected = deliver_batch(path, pending, registered.run_id)
            pending = [row for row in pending if row['messageId'] in rejected]
        limit = QUEUE['maxReceiveCount']
        assert counts == {'delivery-1': 2, 'invalid': limit, 'conflict': limit}, counts
        assert pending == [bad, conflict]
        # Simulated dead letters: a repeat cannot fix a conflict. Only an
        # explicitly corrected intent may be retried, not a fresh trigger ID.
        deliver_batch(path, pending, registered.run_id)
        corrected = dict(accepted, messageId='corrected')
        assert not deliver_batch(path, [corrected], registered.run_id)
        registered.replay()
        assert (registered.epoch, registered.run_id) == identity
        print('Queue model: lost first handler result, receive counts', counts, 'epoch and run', identity, flush=True)

    return registered, redrive


def write(machine, file, value, location="/tmp"):
    machine.succeed(f"echo {shlex.quote(json.dumps(value))} > {location}/{file}.json")


def secret(machine, name, value, path=directory):
    # Use the test driver's transfer channel, never print key material.
    import tempfile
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


def render(function, **args):
    write(active, "args", args)
    return json.loads(active.succeed(f"render {function}"))


def plan(phase, **args):
    write(active, "args", args)
    return json.loads(active.succeed(f"hydra-fleet-plan {phase} < /tmp/args.json"))


def observe():
    return json.loads(dba("observe-fleet"))


def register(vm, actor, *, advertise=False):
    claimant = configs[vm.name]['claimant']
    flag = '' if advertise else ' --no-advertise'
    return (f'timeout 60 {scheduler} register-managed-host-group {directory}/host-group.json '
            f'{claimant} {actor}{flag} --once')


def registered(host, vm, actor, *, advertise=False, reopened=True):
    response = json.loads(host.succeed(register(vm, actor, advertise=advertise)))
    cfg = configs[vm.name]
    assert response['status'] == 'registered' and response['elected'] is True, response
    assert str(response['claimant']) == str(cfg['claimant']) and response['admitted'] == actor, response
    assert response['pool'] == cfg['pool'] and response['history'] == cfg['history'], response
    assert response['reopened'] is reopened and response['directoryUpdated'] is advertise, response
    assert int(response['directoryRevision']) == (2 if advertise else 0), response


def policy(controllers, drain=(), *, reopen=False):
    cfg = render("hostGroupConfig", receipt=receipts["a"], drain=list(drain), allowReopen=reopen)
    for host in controllers:
        write(host, "host-group", cfg, directory)


def members(report):
    ms = report["members"]
    assert len(ms) == len(workers) and {m["host"] for m in ms} == set(hosts), report
    assert all(str(m["claimant"]) == str(configs[m["host"]]["claimant"]) for m in ms), report
    return {m["host"]: m for m in ms}


def inspect_report():
    raw = active.succeed(f"timeout 40 {scheduler} inspect-managed-host-group {directory}/host-group.json")
    return json.loads(raw)


def inspect_group():
    return members(inspect_report())


def reconcile():
    # The packaged controller runs under its actual systemd account. No
    # background timers are enabled during explicit one-shot policy changes.
    active.succeed("systemctl start hydra-host-group")
    raw = active.succeed("cat /run/host-pass.json")
    result = json.loads(raw)
    assert result["elected"] is True, result
    return members(result)


def serving(m, actor):
    return (m["action"] == "keepServing" and m["directoryMatches"] and
            m["live"] == m["admitted"] == m["directoryWorker"] == actor)


def held(m, actor):
    assert m["held"] and m["admitted"] == actor and m["action"] == "keepHeld", m
    assert "closed" not in m, m  # Only a closeIdle action may report a close attempt.


def invocation(vm):
    vm.wait_for_open_port(worker_ports[vm.name], timeout=timedelta(seconds=45))
    actor = vm.succeed("systemctl show hydra-worker -p InvocationID --value").strip()
    assert len(actor) == 32
    return actor


def launch_rows(condition):
    sql = ("SELECT g.request_id,g.generation,g.assignment,g.claimant,s.held,l.state,"
           "convert_from(l.instance,'UTF8'),convert_from(l.quiet_evidence,'UTF8') "
           "FROM hydra_resource_reserved.recoverable_grants g "
           "JOIN hydra_resource_reserved.slot_grants s USING(request_id,generation,operation) "
           "LEFT JOIN hydra_resource_reserved.launches l USING(request_id,generation,assignment) "
           f"WHERE {condition} ORDER BY g.assignment")
    cmd = "psql -XAt -d managed -c " + shlex.quote(sql)
    return [row.split("|") for row in dba(cmd).splitlines()]


def narinfo(job):
    return drvs[job].split('/')[-1].split('-')[0] + '.narinfo'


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
