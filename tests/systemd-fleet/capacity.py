# The production fleet commands on already booted guests. Only EC2, SSM
# and the source of S3 credentials are substituted by the VM fixture.
busy = "pgrep -fx '/nix/store/[^ ]*/bin/sleep 75'"
cmd = f'fleet {state_dir} '


def fleet(action):
    return json.loads(admin.succeed(cmd + action))


def store_witness(vm):
    # Query both registration and bytes. A persistent SQLite entry alone
    # can survive the VM's default tmpfs upper even when its file is gone.
    vm.succeed('test "$(findmnt -n -o FSTYPE -T /nix/.rw-store/upper)" != tmpfs')
    kept = {}
    for path in [*drvs.values(), *outputs.values()]:
        valid = vm.execute(f'nix-store --check-validity {path}')[0] == 0
        exists = vm.execute(f'test -e {path}')[0] == 0
        assert valid == exists, (vm.name, path, valid, exists)
        if valid:
            vm.succeed(f'nix-store --verify-path {path}')
            kept[path] = vm.succeed(f'nix-store -q --hash {path}').strip()
    assert kept.keys() & set(drvs.values()) and kept.keys() & set(outputs.values()), vm.name
    return kept



with subtest('Provision through the pinned forward, then install observer views without DBA access'):
    host_keys = {}
    connect_operator(applications, host_keys)
    admin.succeed(f'rmdir {state_dir}/inputs', f'rm {state_dir}/identity.pub', cmd + 'credentials')
    pinned = ''.join(f'{ssm_ids[name]} {key}\n' for name, key in sorted(host_keys.items()))
    secret(admin, 'known_hosts', pinned, state_dir)
    secret(admin, 'expected-account', '123456789012', state_dir)
    secret(admin, 'ca.pem', ca_pem, f'{state_dir}/inputs')
    secret(admin, 'admin-password', ADMIN_PW, state_dir)
    admin.succeed('systemctl start writer-forward')
    admin.wait_for_open_port(15432)
    admin.succeed(cmd + 'bootstrap')
    admin.fail(cmd + 'bootstrap')
    admin.succeed(f'rm {state_dir}/admin-password')
    dba_sql('ALTER ROLE hydra_admin NOLOGIN PASSWORD NULL;')
    pub_creds, recv_creds = storage.provision_garage()
    admin.succeed(cmd + 'prepare', cmd + 'finalize')
    admin.fail(cmd + 'checkpoint')
    admin.succeed(cmd + 'grants')
    admin.fail(cmd + 'grants')
    admin.succeed(cmd + 'checkpoint', cmd + 'verify', cmd + 'verify-settled')
    for db, table in [('source_a', 'hydra_jobset_run_registry.runs'),
                      ('journal_b', 'hydra_evaluation_journal.reports'),
                      ('ledger_a', 'hydra_resource_reserved.slot_grants'),
                      ('managed', 'hydra_resource_reserved.recoverable_requests')]:
        login = (f'PGHOST={RDS_HOST} PGHOSTADDR=127.0.0.1 PGPORT=15432 PGSSLMODE=verify-full '
                 f'PGSSLROOTCERT={state_dir}/inputs/ca.pem PGPASSWORD=$(cat {state_dir}/inputs/observer-password) '
                 f'psql -Xw -U hydra_observer -d {db} -c ')
        for query in (f'SELECT * FROM {table} LIMIT 0', f'DELETE FROM {table} WHERE false'):
            assert 'permission denied' in admin.fail(login + shlex.quote(query) + ' 2>&1')
    authorities = {lane: vm.succeed('hydra-fleet-install journal-receipt').strip() for lane, vm in evaluators.items()}
    write(primary, 'authorities', authorities)
    receipts = {lane: json.loads(primary.succeed(f'hydra-fleet-install setup-receipt {lane} < /tmp/authorities.json'))
                for lane in lanes}
    assert authorities['a'] != authorities['b']
    for lane in lanes:
        receipt = receipts[lane]
        rule = receipt['managedWarmQueue']['rule']
        assert rule['authority'] == authorities['a'] and rule['profile'] == 'lane-' + lane
        assert {k: receipt[k] for k in ('host', 'port')} == endpoints['evaluators']['a']
    recoveries = RecoveryBook(receipts['a']['managedWarmQueue']['wireHistory'], 'probe-receiver')
    trust = json.loads(admin.succeed(f'cat {state_dir}/public.json'))
    cache_pub = trust['artifact']
    staging_pub = ' '.join(trust['staging'][name] for name in sorted(trust['staging']))
    assert len(set(staging_pub.split())) == len(controls)
    drvs = {lane: primary.succeed(f'readlink -f {inputs}/{lane}.drv').strip() for lane in lanes}
    outputs = {lane: primary.succeed(f'nix-store -q --outputs {drv}').strip() for lane, drv in drvs.items()}
    for vm, _ in workers:
        for path in [*drvs.values(), *outputs.values()]:
            vm.succeed(f'test ! -e {path}')
        secret(vm, 'aws', pub_creds)

with subtest('Arm gates before activation, verify two live worker identities and retain the floor'):
    configs = {vm.name: json.loads(vm.succeed(f'cat {directory}/worker.json')) for vm, _ in workers}
    original = fleet('first-start')
    assert sorted(original) == ['worker1', 'worker2']
    assert all(invocation(vm) == original[vm.name] for vm, _ in workers)
    for host in controls:
        host.fail('systemctl is-active hydra-gateway hydra-scheduler hydra-host-group.timer')
    admin.succeed(cmd + 'activate')
    retry(lambda _: all(m['readyForLaunch'] for m in inspect_group().values()), timeout=timedelta(seconds=60))
    binding = fleet('track')
    assert binding['wireHistory'] == recoveries.history
    assert all(binding['admissions'][name]['invocation'] == actor for name, actor in original.items())
    assert fleet('capacity') == dict(active=2, desired=0, pending=0, charged=0, change=None)
    admin.fail(cmd + 'track')



with subtest('Prepare an independent capacity replica, without application passwords or signing keys'):
    standby.start()
    standby.wait_for_unit('sshd.service')
    public = admin.succeed(f'ssh-keygen -y -f {state_dir}/identity').strip()
    standby.succeed('install -m 700 -d /root/.ssh')
    secret(standby, 'authorized_keys', public + '\n', '/root/.ssh')
    standby_key = standby.succeed("cut -d' ' -f1-2 /etc/ssh/ssh_host_ed25519_key.pub").strip()
    secret(admin, 'spare-pin', 'standby ' + standby_key + '\n', state_dir)
    assert fleet('replica /root/seed') == dict(controller='control', settled=True)
    admin.succeed(f'cd {state_dir} && tar -C /root/seed -cf - . | '
                  'ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=spare-pin '
                  f'-i identity root@standby "umask 077; mkdir {state_dir} && tar -C {state_dir} -xf -"')
    standby.succeed(f'test ! -e {state_dir}/inputs/password-control', f'test ! -e {state_dir}/inputs/artifacts')
    assert json.loads(standby.succeed(cmd + 'capacity')) == fleet('capacity')
    # The secondary alone can choose the first controller and its own route.
    for name in ('peer', 'spare'):
        standby.succeed(f'touch /run/{name}.offline')
    assert json.loads(standby.succeed(cmd + 'audit')) == dict(controller='control', settled=True)
    # Separate local witness for one-shot audits. Do not stop the supervisor
    # or share its lock directory in order to inspect the takeover.
    assert json.loads(standby.succeed(cmd + 'replica /root/watch-seed')) == dict(controller='control', settled=True)
    standby.succeed('rm /run/peer.offline /run/spare.offline')
    for first, second in ((evaluator1, evaluator3), (evaluator2, evaluator4)):
        for vm in (first, second):
            vm.succeed('systemctl is-active hydra-evaluator')
        second.fail('test -e /var/lib/hydra-fleet-install/journal-started')
        assert first.succeed(f'cat {directory}/evaluator.json') == second.succeed(f'cat {directory}/evaluator.json')
    # Even membership in the managed object owner must not let a worker
    # overwrite the coordinator's command stream. Observer access is read-only.
    rights = dba_sql(r'''\connect managed
      SELECT NOT has_table_privilege('hydra_worker','fleet_capacity.current','UPDATE')
         AND NOT has_table_privilege('hydra_observer','fleet_capacity.current','UPDATE')
         AND NOT has_table_privilege('hydra_capacity','fleet_capacity.current','DELETE')
         AND NOT has_table_privilege('hydra_capacity','hydra_resource_reserved.slot_grants','UPDATE')
         AS restricted;''')
    assert [line.strip() for line in rights.splitlines()].count('t') == 1, rights

def down(vm):
    name = vm.name
    actor = invocation(vm)
    assert fleet('scale') == dict(worker=name, phase='stopping')
    vm.fail('systemctl is-active hydra-worker')
    closed = inspect_group()[name]
    assert closed['held'] is False and closed['admitted'] is None and closed['directoryWorker'] == actor, closed
    # A second process must not send the provider request twice, even if
    # the observed cloud state is still running after the first response.
    assert fleet('scale')['observed'] == 'running'
    vm.shutdown()
    admin.succeed(f'touch /run/{name}.stopped')
    assert fleet('scale') == dict(worker=name, phase='stopped')


with subtest('Power down both persistent guests and retain only the controllers and evaluators'):
    down(worker2)
    # A failed RouteCheck is not a provider stop, nor evidence that a
    # held assignment can move. Cut the data route only; leave SSM, the
    # gate and worker process intact and check no power effect is issued.
    cut = 'OUTPUT -p tcp -d worker1 --dport 20070 -j REJECT'
    control.succeed('iptables -I ' + cut)
    try:
        assert fleet('scale') == dict(active=0, desired=0, pending=0, charged=0, change=None,
                                      unreachable=['worker1'], waiting='worker-route')
        assert invocation(worker1) == original['worker1']
        assert admin.succeed('cat /run/provider/power-actions').splitlines() == ['stop-instances worker2']
    finally:
        control.succeed('iptables -D ' + cut)
    down(worker1)
    assert fleet('scale') == dict(active=0, desired=0, pending=0, charged=0, change=None)
    for ctl in controls:
        ctl.succeed('hydra-fleet-ready')
        # The timers no longer need to enter an election after track. A
        # second control may still hold the advisory lock, skipping a tick.
        ctl.wait_until_succeeds('systemctl start hydra-host-group && '
                               "jq -es 'length == 1 and .[0].mode == \"inspect\"' /run/host-pass.json")
    pool = ['hydra-planner', 'hydra-scheduler', 'hydra-reconcile-a', 'hydra-reconcile-b']
    def overflow(status):
        for unit in pool:
            check = f'systemctl show --value -p StatusText {unit} | grep -Fx {shlex.quote(status)}'
            spare.wait_until_succeeds(check, timeout=timedelta(seconds=110))
            parent = spare.succeed(f'systemctl show --value -p MainPID {unit}').strip()
            children = spare.succeed(f'cat /proc/{parent}/task/{parent}/children').split()
            assert len(children) == int(status != 'Standby'), (unit, children)
    serving_status = 'Running controller process'
    gateway_id = spare.succeed('systemctl show --value -p InvocationID hydra-gateway')
    overflow('Standby')

with subtest('Demand wakes the right guest; re-challenge after reboot, never reuse a systemd identity'):
    def ingress(path, payload):
        data = '' if payload is None else '--json ' + shlex.quote(json.dumps(payload))
        return json.loads(active.succeed(f'curl -fsS --max-time 12 {data} http://localhost:8082{path}'))

    for ctl in controls:
        ctl.succeed('systemctl is-active hydra-host-group.timer hydra-ingress',
                    'curl -fsS http://localhost:8082/api/v1/ready | jq -e .ready')
        for old in ['probe-a', 'v2-' + '0' * 64 + '-old']:
            bad = shlex.quote(json.dumps(dict(triggerId=old, force=True)))
            status = ctl.succeed(f"curl -sS -o /dev/null -w '%{{http_code}}' --json {bad} "
                                 "http://localhost:8082/api/v1/jobsets/demo/a/trigger")
            assert status == '400', status
    jobs = {f"v2-{binding['wireHistory']}-probe-{lane}": lane for lane in lanes}
    runs = {lane: DemoRun(ingress, lane, tid, force=True) for tid, lane in jobs.items()}
    assert [runs[lane].run_id for lane in lanes] == [1, 1001]
    active = peer
    # Real handler, simulated partial batch. Direct work has already been
    # accepted on control. Replay both on peer and refuse a foreign history.
    records = [dict(messageId=lane, body=json.dumps(dict(run.payload, lane=lane))) for lane, run in runs.items()]
    foreign = dict(lane='a', triggerId='v2-' + '0' * 64 + '-old', force=True)
    records.append(dict(messageId='other', body=json.dumps(foreign)))
    trace = json.loads(admin.succeed(shlex.join(['grouped-delivery', binding['wireHistory'], json.dumps(records)])))
    assert trace['batch'] == dict(batchItemFailures=[dict(itemIdentifier='other')]), trace
    assert set(trace['receipts']) == set(lanes)
    for lane, receipt in trace['receipts'].items():
        assert receipt['replayed'] is True and receipt['runId'] == runs[lane].run_id, receipt
    retry(lambda _: fleet('capacity')['pending'] == 2, timeout=timedelta(seconds=90))
    assert fleet('capacity') == dict(active=0, desired=2, pending=2, charged=0, change=None)
    overflow(serving_status)
    assert not launch_rows('true')
    actors = {}
    for vm, _ in workers:
        name = vm.name
        assert fleet('scale') == dict(worker=name, phase='starting')
        assert fleet('scale')['observed'] == 'stopped'
        vm.start()
        vm.wait_for_unit('multi-user.target')
        vm.succeed('test -e /var/lib/execution', 'test -d /var/lib/hydra-fleet-install/config')
        vm.fail('systemctl is-active hydra-worker')
        admin.succeed(f'rm /run/{name}.stopped')
        if vm == worker1:
            admin.succeed(f'touch /run/{name}.offline')
            assert fleet('scale')['waiting'] == 'ssm'
            vm.fail('systemctl is-active hydra-worker')
            admin.succeed(f'rm /run/{name}.offline')
        # Stand-in for the instance profile; never give credentials to controllers.
        secret(vm, 'aws', pub_creds)
        result = fleet('scale')
        actors[name] = invocation(vm)
        assert result == dict(worker=name, phase='admitted', invocation=actors[name])
        assert actors[name] != original[name]
        row = inspect_group()[name]
        assert row['directoryRevision'] == 2 and row['directoryWorker'] == actors[name], row
        if vm == worker1:
            # Hold the first demo build at its sleep until the other guest
            # boots, so simultaneous demand is independent of boot speed.
            vm.wait_until_succeeds(busy, timeout=timedelta(seconds=75))
            vm.succeed(f'kill -STOP $({busy})')
    retry(lambda _: len(launch_rows("s.held AND l.state='claimed'")) == 2, timeout=timedelta(seconds=60))
    assert {row[6] for row in launch_rows('s.held')} == set(actors.values())
    assert fleet('scale') == dict(active=2, desired=2, pending=2, charged=2, change=None)
    worker1.succeed(f'kill -CONT $({busy})')
    for lane, run in runs.items():
        assert run.wait(150) == outputs[lane]
        run.replay()
    retry(lambda _: not launch_rows('s.held'), timeout=timedelta(seconds=60))
    admin.succeed(cmd + 'checkpoint', cmd + 'verify-settled')
    # Run separately, after proving actual uncached work on both cold machines.
    # A repeated canary must not submit a third pair of requests.
    canary = fleet('canary')
    assert canary['wireHistory'] == recoveries.history and canary == fleet('canary')
    probes = {}
    for lane, rid in zip(lanes, (2, 1002)):
        result = canary['runs'][lane]
        assert result['runId'] == rid and result['path'] == outputs[lane]
        probe = DemoRun(ingress, lane, result['triggerId'], force=True, expect_replay=True)
        assert (probe.epoch, probe.run_id, probe.wait(30)) == (result['epoch'], rid, outputs[lane])
        probes[lane] = probe
        runs[lane].replay()
    retained = {vm.name: store_witness(vm) for vm, _ in workers}
    assert set().union(*retained.values()) == {*drvs.values(), *outputs.values()}
    down(worker2)
    down(worker1)
    assert fleet('capacity') == dict(active=0, desired=0, pending=0, charged=0, change=None)
    calls = admin.succeed('cat /run/provider/power-actions').splitlines()
    assert calls == ['stop-instances worker2', 'stop-instances worker1', 'start-instances worker1',
                     'start-instances worker2', 'stop-instances worker2', 'stop-instances worker1'], calls
    print('Bounded capacity: 2 -> 0 -> 2 -> 0, two new actors, six unique power transitions', flush=True)


with subtest('Keep a controller and one listener per journal down, with accepted and new work'):
    # Keep the original all-controller canary acceptance above. The following
    # registrations are a NEW pair, not a weakened substitute for that canary.
    overflow('Standby')
    active = primary
    lost = {lane: f"v2-{binding['wireHistory']}-loss-{lane}" for lane in lanes}
    before = DemoRun(ingress, 'a', lost['a'], force=True)
    retry(lambda _: fleet('capacity')['pending'] == 1, timeout=timedelta(seconds=90))
    # Fence only after the evaluation has selected its child and released
    # the producer. A listener replica cannot resume a killed producer.
    retry(lambda _: dba('psql -XAt -d ledger_a -c "SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE held"').strip() == '0',
          timeout=timedelta(seconds=60))
    control.crash()
    evaluator1.crash()
    evaluator2.crash()
    active = peer
    for operator_host in (admin, standby):
        operator_host.succeed('touch /run/control.offline')
    overflow(serving_status)
    peer.wait_until_succeeds("curl -fsS http://localhost:8082/api/v1/ready | jq -e .ready")
    before.replay()
    after = DemoRun(ingress, 'b', lost['b'], force=True)
    assert [before.run_id, after.run_id] == [3, 1003]
    retry(lambda _: fleet('capacity')['pending'] == 2, timeout=timedelta(seconds=120))
    assert fleet('capacity') == dict(active=0, desired=2, pending=2, charged=0, change=None)
    standby.succeed('touch /run/worker1.stopped /run/worker2.stopped')
    # The replica still has the original two-running snapshot. No file copies
    # after track; power state comes only from the elected PostgreSQL journal.
    # Use the same NixOS service on both machines. No command on the
    # standby is necessary when the old writer and its forward disappear.
    replica_dir = '/var/lib/hydra-capacity'
    for host, src in ((admin, '/root/seed'), (standby, '/root/watch-seed')):
        host.succeed(f'mv {src} {replica_dir}', f'chown -R hydra-capacity:hydra-capacity {replica_dir}')
    admin.succeed('chown hydra-capacity:hydra-capacity /run/provider/power-actions', 'touch /run/drop-reply', 'systemctl start hydra-capacity')
    admin.wait_for_file('/run/provider/request-accepted', timeout=timedelta(seconds=100))
    assert admin.succeed('tail -1 /run/provider/power-actions').strip() == 'start-instances worker1'
    standby.succeed('systemctl start hydra-capacity')
    service_id = standby.succeed('systemctl show --value -p InvocationID hydra-capacity').strip()
    assert len(service_id) == 32
    def wait_pass(predicate, seconds=120):
        # Journal contains JSON from each complete pass, plus systemd records.
        standby.wait_until_succeeds('journalctl -u hydra-capacity -b --no-pager -o cat | '
            + shlex.join(['jq', '-Rse', 'split("\\n") | map(fromjson?) | any(.[]; ' + predicate + ')']),
            timeout=timedelta(seconds=seconds))
    wait_pass('.phase == "standby"', 30)
    standby.fail('test -e /run/provider/power-actions')
    admin.crash()
    print('Lost elected operator with one outstanding start; competing replica did not dispatch', flush=True)

with subtest('Surviving replica observes the lost start and supervises the entire return to zero'):
    wait_pass('.change.worker == "worker1" and .change.phase == "starting" and .observed == "stopped"')
    standby.fail('test -e /run/provider/power-actions')
    # Emulate only the AWS boundary: respond to requests from the unmodified
    # systemd service. Never issue an operator scale command after owner loss.
    resumed_actors = {}
    def provider_boot(machine):
        name = machine.name
        machine.start()
        machine.wait_for_unit('multi-user.target')
        machine.fail('systemctl is-active hydra-worker')
        assert store_witness(machine) == retained[name], name
        print('Verified the same Nix store paths and bytes before readmission:', name, flush=True)
        secret(machine, 'aws', pub_creds)
        standby.succeed(f'rm /run/{name}.stopped')
        wait_pass(f'.phase == "admitted" and .worker == "{name}"')
        actor = invocation(machine)
        wait_pass(f'.phase == "admitted" and .worker == "{name}" and .invocation == "{actor}"')
        assert actor not in {actors[name], original[name]}
        row = inspect_group()[name]
        assert row['directoryRevision'] == 3 and row['directoryWorker'] == actor, row
        resumed_actors[name] = actor

    provider_boot(worker1)
    restarted = [worker1]
    # Both outputs may already be in local stores. Demand can fall to one
    # or zero before the next pass; do not force an unnecessary second start.
    wait_pass('(.phase == "starting" and .worker == "worker2") or '
              '(.phase == "stopping" and .worker == "worker1")', 270)
    first_effect = standby.succeed('cat /run/provider/power-actions').splitlines()
    if first_effect == ['start-instances worker2']:
        restarted.append(worker2)
        provider_boot(worker2)
    else:
        assert first_effect == ['stop-instances worker1'], first_effect
    starts = ['start-instances worker2'] if worker2 in restarted else []
    for lane, check in zip(lanes, (before, after)):
        try:
            assert check.wait(180) == outputs[lane]
        except AssertionError:
            # No further dispatch on a failed run. Inspect the exact held
            # launch and origin reads without altering gates or cache trust.
            print('Unsettled launch rows:', launch_rows('s.held'), flush=True)
            for machine in restarted:
                print(machine.name, 'store witness:', store_witness(machine), flush=True)
                for server in (peer, spare):
                    for job in lanes:
                        count = server.execute(staged(server, narinfo(job), client=machine) + ' | wc -l')[1].strip()
                        print('Origin read count', server.name, machine.name, job, count, flush=True)
            raise
        check.replay()
        runs[lane].replay()
        probes[lane].replay()
    retry(lambda _: not launch_rows('s.held'), timeout=timedelta(seconds=60))
    for machine in reversed(restarted):
        name = machine.name
        wait_pass(f'.phase == "stopping" and .worker == "{name}"')
        if machine == restarted[-1]:
            # The power effect has been requested but no guest has been
            # shut down yet. Verify settlement independently of the service.
            assert json.loads(standby.succeed(cmd + 'audit')) == dict(controller='peer', settled=True)
        assert standby.succeed('tail -1 /run/provider/power-actions').strip() == 'stop-instances ' + name
        machine.fail('systemctl is-active hydra-worker')
        machine.shutdown()
        standby.succeed(f'touch /run/{name}.stopped')
        wait_pass(f'.phase == "stopped" and .worker == "{name}"')
    wait_pass('.active == 0 and .desired == 0 and .pending == 0 and .charged == 0 and .change == null')
    assert service_id == standby.succeed('systemctl show --value -p InvocationID hydra-capacity').strip()
    standby.succeed('systemctl stop hydra-capacity')
    assert standby.succeed('cat /run/provider/power-actions').splitlines() == starts + [
        'stop-instances ' + machine.name for machine in reversed(restarted)]
    assert json.loads(standby.succeed(cmd + 'capacity')) == dict(active=0, desired=0, pending=0, charged=0, change=None)
    assert json.loads(standby.succeed(cmd + 'audit')) == dict(controller='peer', settled=True)
    print('Same standby service invocation: observed, admitted, drained and returned to zero', flush=True)
    overflow(serving_status)
    assert gateway_id == spare.succeed('systemctl show --value -p InvocationID hydra-gateway')
    print('Survivor-only: old and new work, exact replay, fresh admissions and final settlement', flush=True)

with subtest('Both powered-off workers left two independently recoverable signed outputs'):
    # Only grant SELECT on existing Hydra tables. This observer does not
    # inherit the control role and cannot connect to the evaluator journals.
    sql = [f"CREATE ROLE hydra_receiver LOGIN PASSWORD '{receiver_password}';"]
    for db in receiver_databases:
        sql.extend([f"GRANT CONNECT ON DATABASE {db} TO hydra_receiver;", rf"\connect {db}",
                    "SELECT format('GRANT USAGE ON SCHEMA %I TO hydra_receiver; "
                    "GRANT SELECT ON ALL TABLES IN SCHEMA %I TO hydra_receiver;', nspname, nspname) "
                    "FROM pg_namespace WHERE starts_with(nspname, 'hydra_')", r"\gexec"])
    dba_sql("\n".join(sql))
    # The three pairs share only two output paths. Give each pair a fresh
    # receiver disk. Never count a warm path as another cold verification.
    batches = [list(runs.values()), list(probes.values()), [before, after]]
    all_runs = [item for batch in batches for item in batch]
    assert [item.run_id for item in all_runs] == [1, 1001, 2, 1002, 3, 1003]
    wanted_runs = {item.run_id: (item.lane, item.trigger_id) for item in all_runs}
    jobs.update({item.trigger_id: item.lane for item in all_runs})
    assert len(jobs) == 6
    immutable = read_evidence(read_release_rows)
    chosen, open_holds = exact_evaluations(immutable, wanted_runs, None, shared=True)
    assert not immutable['lanes']['b']['attempts']
    assert {a[0] for a in immutable['lanes']['a']['attempts']} == wanted_runs.keys()
    print('One primary journal for all six evaluations across both jobsets; no spurious successor', flush=True)
    assert not open_holds and chosen == {item.run_id: drvs[item.lane] for item in all_runs}
    # Even a matching store path is not evidence for the correct assignment.
    # Check observed live service identities, not identities copied from SQL.
    by_child = {row[0]: row[1] for row in immutable['children']}
    by_claimant = {int(claimant): vm.name for vm, claimant in workers}
    authorized = assignments(immutable['builds'], managed=True)
    assert len(authorized) == 6
    for (child, attempt), row in authorized.items():
        assert attempt == 0 and row[2] == 'succeeded' and row[3] == row[4] and row[6] is False
        boots = resumed_actors if by_child[child] in (3, 1003) else actors
        assert row[8:11] == ['retired-claimed', boots[by_claimant[row[7]]].encode().hex(), b'whole-action-joined'.hex()]
    winners = [json.loads(line) for line in read_release_rows('managed', _WINNERS).splitlines()]
    receiver_boots = set()
    for index, batch in enumerate(batches):
        if index:
            receiver.shutdown()
        receiver.start()
        receiver.wait_for_unit('multi-user.target')
        receiver_boots.add(receiver.succeed('cat /proc/sys/kernel/random/boot_id').strip())
        assert len(receiver_boots) == index + 1
        secret(receiver, 'aws', recv_creds)
        receiver.succeed(f"ln -s /etc/hydra-receiver.conf {directory}/pg.conf")
        check_db = "PGSERVICEFILE=/etc/hydra-receiver.conf psql -XAt -v ON_ERROR_STOP=1 -d service=managed -c "
        receiver.succeed(check_db + "'SELECT count(*) FROM hydra_resource_reserved.launches'")
        denied = receiver.fail(check_db + "'DELETE FROM hydra_resource_reserved.launches WHERE false' 2>&1")
        assert "permission denied" in denied, denied
        for run in batch:
            run.recover(recover)
        assert len(recoveries.confirmations) == 2 * (index + 1)
        print('Verified two cold signed recoveries with zero worker guests:', [item.run_id for item in batch], flush=True)
    recoveries.check(winners, immutable, wanted_runs, chosen, {item.run_id: item.output for item in all_runs})
    assert len({value[0] for value in recoveries.confirmations.values()}) == 6
    assert read_evidence(read_release_rows) == immutable
    print('Six exact registrations, winning assignments and cold signed confirmations on three fresh receiver disks', flush=True)
