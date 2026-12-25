# The single-server test uses peer auth. In the Patroni variant only the
# out-of-band test assertions and explicit DBA steps use the local socket.
def dba(command):
    if db_nodes:
        return writer_node.succeed(f"PGHOST=/var/lib/patroni PGUSER=postgres {command}")
    return infra.succeed("su - postgres -c " + shlex.quote(command))


def dba_sql(sql):
    return dba("psql -Xq -v ON_ERROR_STOP=1 <<'SQL'\n" + sql + "\nSQL")


def writer_tunnel(via=control):
    # An authenticated path from the operator via a pinned controller's loopback proxy.
    # No credentials in the forward; libpq verifies the logical writer name.
    if db_nodes:
        assert via in controls
        admin.succeed("systemctl stop writer-tunnel.service 2>/dev/null || :",
                      f"systemd-run --unit=writer-tunnel --collect --working-directory={state_dir} "
                      "$(command -v ssh) -NT -F /dev/null -o ExitOnForwardFailure=yes -o BatchMode=yes "
                      "-o IdentitiesOnly=yes -i identity -o StrictHostKeyChecking=yes -o UserKnownHostsFile=known_hosts "
                      f"-o GlobalKnownHostsFile=/dev/null -L 127.0.0.1:5432:127.0.0.1:5432 root@{via.name}")
        admin.wait_for_open_port(5432, timeout=timedelta(seconds=25))


def check_proxy(vm, command, leader):
    query = ("SELECT host(inet_server_addr()), pg_is_in_recovery(), ssl FROM pg_stat_ssl "
             "WHERE pid=pg_backend_pid()")
    expected = db_addresses[leader.name] + '|f|t'
    vm.wait_until_succeeds(f"{command} -c {shlex.quote(query)} | grep -Fx {shlex.quote(expected)}",
                           timeout=timedelta(seconds=60))


def app_routes(leader):
    for vm in applications:
        service = 'journal_' + next(lane for lane in lanes if evaluators[lane] == vm) if vm in evaluators.values() else 'managed'
        cmd = f'PGSERVICEFILE={directory}/pg.conf PGCONNECT_TIMEOUT=3 psql -XqAtw -d service={service}'
        check_proxy(vm, cmd, leader)


def retained_reports(node):
    # Compare the complete journal and matching ledger reports, not just
    # authority IDs, run counts or one prefix. Only the first pair exists.
    reports = {}
    for lane in lanes:
        for db, query in [
            (f'journal_{lane}', "SELECT invocation,number,ordinal,encode(report,'hex') "
                                "FROM hydra_evaluation_journal.reports ORDER BY 1,2,3"),
            (f'ledger_{lane}', "SELECT request_id,generation,operation,ordinal,encode(name,'hex'),encode(report,'hex') "
                               "FROM hydra_resource_reserved.report_rows ORDER BY 1,2,3,4"),
        ]:
            cmd = local_db.replace('-d postgres', f'-d {db}')
            rows = node.succeed(f'{cmd} -c {shlex.quote(query)}').splitlines()
            assert rows and all(r.split('|')[-1] for r in rows), db
            if db.startswith('ledger'):
                assert {int(r.split('|')[0]) for r in rows} == {runs[lane].run_id}, db
            reports[db] = rows
    return reports


def replay_position(candidate):
    # A power cut can leave a partial WAL tail. Record rather than bypass
    # the upstream promotion guard, even in the negative case.
    sql = ("SELECT pg_is_in_recovery(),pg_is_wal_replay_paused(),"
           "pg_last_wal_replay_lsn(),pg_last_wal_receive_lsn()")
    print(f'{candidate.name} recovery|paused|replay|received:',
          candidate.succeed(f'{local_db} -c {shlex.quote(sql)}').strip(), flush=True)


def complete_boundary(original, candidate):
    # Controlled ablation for H7, ONLY after the acknowledged registration.
    # The writer can send a complete WAL page ending mid-record even after
    # all client work has committed. Require an observed complete frontier
    # for this cut. Never change the promotion predicate on any candidate.
    assert candidate.name in db_nodes
    query = ("WITH fence AS MATERIALIZED (SELECT pg_current_wal_insert_lsn() AS inserted) "
             "SELECT inserted FROM fence, pg_stat_replication WHERE sync_state='sync' "
             f"AND application_name='{candidate.name}' AND state='streaming' "
             "AND pg_current_wal_flush_lsn() >= inserted AND replay_lsn >= inserted")
    lsn = original.wait_until_succeeds(f'{local_db} -c {shlex.quote(query)} | grep -Ex "[0-9A-F]+/[0-9A-F]+"',
                                        timeout=timedelta(seconds=45)).strip()
    print('Acknowledged cut: synchronous replay through writer insertion point', lsn, flush=True)


def fail_over(probe, at_cut, *, after_cut=None, acknowledged=False):
    # The callback samples the boundary *after* readiness, immediately
    # before and after cutting power. Do not time a crash from a sleep.
    global writer_node
    original, candidate = live_writer(probe)
    assert original == writer_node
    proc = original.process
    assert proc is not None and proc.poll() is None
    print(f'Crashing {original.name}, named standby {candidate.name}')
    replay_position(candidate)
    at_cut()
    if acknowledged:
        complete_boundary(original, candidate)
    original.crash()
    assert proc.poll() is not None
    at_cut()
    if after_cut is not None:
        after_cut()
    replay_position(candidate)
    writer_node, synchronous = live_writer(probe, original.name)
    assert writer_node == candidate and synchronous != original
    return original


def rejoin(original, probe):
    original.start()
    original.wait_for_unit('patroni.service')
    # A returning process can already stream WAL before its etcd member is
    # healthy. Demand all three linearizable health probes before a new cut.
    for ip in db_addresses.values():
        original.wait_until_succeeds(f"curl -fsS --max-time 3 http://{ip}:2379/health | grep -Eq "
                                  "'\"health\":[[:space:]]*\"true\"'", timeout=timedelta(seconds=90))
    # The read-only flag alone does not show that a replica has caught up.
    # Require a post-promotion WAL position and confirm streaming at both ends.
    lsn = writer_node.succeed(local_db + " -c 'SELECT pg_current_wal_flush_lsn()'").strip()
    assert re.fullmatch('[A-F0-9]+/[A-F0-9]+', lsn), lsn
    check = ("SELECT pg_is_in_recovery() AND current_setting('transaction_read_only')='on' "
             f"AND pg_last_wal_replay_lsn()>='{lsn}'::pg_lsn "
             "AND EXISTS (SELECT FROM pg_stat_wal_receiver WHERE status='streaming')")
    original.wait_until_succeeds(f'{local_db} -c {shlex.quote(check)} | grep -x t', timeout=timedelta(seconds=150))
    assert 'read-only' in original.fail(local_db + " -c 'CREATE TABLE rejoin_probe(n int)' 2>&1")
    streaming = "SELECT count(*) FROM pg_stat_replication WHERE state='streaming'"
    writer_node.wait_until_succeeds(f'{local_db} -c {shlex.quote(streaming)} | grep -x 2', timeout=timedelta(seconds=60))
    assert live_writer(probe)[0] == writer_node
    # A hard stop has previously left a local Patroni cache undecodable.
    # Check the file itself after recovery, without printing its contents.
    cache_ok = ("WITH cfg AS (SELECT pg_read_file('patroni.dynamic.json')::jsonb AS c) "
                "SELECT (c->>'synchronous_mode_strict')::bool AND "
                "c#>>'{postgresql,parameters,synchronous_commit}'='remote_apply' FROM cfg")
    original.wait_until_succeeds(f'{local_db} -c {shlex.quote(cache_ok)} | grep -x t', timeout=timedelta(seconds=60))


def registrations(node, lane):
    # Keep the exact scope, trigger, submission and binding, not just counts.
    sql = ("SELECT invocation, encode(scope,'hex'), encode(trigger_id,'hex'), "
           "encode(submission,'hex'), encode(binding,'hex') "
           "FROM hydra_jobset_run_registry.runs ORDER BY invocation")
    cmd = local_db.replace('-d postgres', f'-d source_{lane}')
    return node.succeed(f'{cmd} -c {shlex.quote(sql)}').splitlines()


def interrupt_trigger_commit():
    # Block the real INSERTs with table locks. B is the known-aborted control.
    # On A release the lock but briefly pause the synchronous WAL receiver so
    # COMMIT cannot return. No changes to synchronous_commit or Hydra tables.
    # The promoted standby may or may not have the unacknowledged A row.
    global writer_node
    original, candidate = live_writer(peer)
    assert original == writer_node
    callers = {"a": control, "b": peer}
    backend = {}
    for lane in lanes:
        assert not registrations(original, lane)
        script = f"""BEGIN;
        SET application_name = 'hold-{lane}';
        LOCK TABLE hydra_jobset_run_registry.runs IN SHARE MODE;
        SELECT pg_sleep(90);
        ROLLBACK;
        """
        original.succeed(f'systemd-run --unit=hold-{lane} $(command -v psql) -Xqw -v ON_ERROR_STOP=1 '
                         f'-h /var/lib/patroni -U postgres -d source_{lane} -c {shlex.quote(script)}')
        holder = (f"SELECT pid FROM pg_stat_activity WHERE application_name='hold-{lane}' "
                  "AND wait_event='PgSleep'")
        original.wait_until_succeeds(f'{local_db} -c {shlex.quote(holder)} | grep -Ex "[0-9]+"',
                                     timeout=timedelta(seconds=15))
        payload = json.dumps({'triggerId': f'probe-{lane}', 'force': True})
        # Keep the first client asynchronous. There must not be a receipt
        # until after the cut; a response error is not a commit oracle.
        callers[lane].succeed(f'systemd-run --unit=trigger-{lane} $(command -v curl) -sS --max-time 75 '
                        f'--output /run/trigger-{lane}.json --json {shlex.quote(payload)} '
                        f'http://localhost:8080/api/v1/jobsets/demo/{lane}/trigger')
        blocked = (f"SELECT pid FROM pg_stat_activity WHERE datname='source_{lane}' AND usename='hydra_control' "
                   f"AND ({holder}) = ANY(pg_blocking_pids(pid)) AND query LIKE '%register_run(%'")
        original.wait_until_succeeds(f'{local_db} -c {shlex.quote(blocked)} | grep -Ex "[0-9]+"',
                                     timeout=timedelta(seconds=15))
        backend[lane] = original.succeed(f'{local_db} -c {shlex.quote(blocked)}').strip()
        assert backend[lane].isdecimal()
    assert live_writer(peer) == (original, candidate)
    wal = candidate.succeed(local_db + " -c \"SELECT pid FROM pg_stat_wal_receiver WHERE status='streaming'\"").strip()
    assert wal.isdecimal()
    # Recheck *the same* client PIDs in a single sample, not an unrelated
    # backend's SyncRep wait. psql submits COMMIT as a separate statement.
    check = ("SELECT count(*) FROM pg_stat_activity WHERE state='active' AND ("
             f"(pid={backend['a']} AND wait_event='SyncRep' AND query LIKE 'COMMIT%') OR "
             f"(pid={backend['b']} AND wait_event_type='Lock' AND query LIKE '%register_run(%'))")
    release = "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name='hold-a'"
    proc = original.process
    assert proc is not None and proc.poll() is None
    candidate.succeed(f'kill -STOP {wal}')
    try:
        original.succeed(f'{local_db} -c {shlex.quote(release)} | grep -x t')
        original.wait_until_succeeds(f'{local_db} -c {shlex.quote(check)} | grep -x 2', timeout=timedelta(seconds=5))
        for lane, caller in callers.items():
            caller.succeed(f'systemctl is-active trigger-{lane}', f'test ! -s /run/trigger-{lane}.json')
        original.succeed(f'{local_db} -c {shlex.quote(check)} | grep -x 2')
        original.crash()
        assert proc.poll() is not None
    finally:
        candidate.succeed(f'kill -CONT {wal}')
    replay_position(candidate)
    writer_node, synchronous = live_writer(peer, original.name)
    assert writer_node == candidate and synchronous != original
    for lane, caller in callers.items():
        caller.wait_until_fails(f'systemctl is-active trigger-{lane}', timeout=timedelta(seconds=80))
        body = caller.succeed(f'if test -s /run/trigger-{lane}.json; then cat /run/trigger-{lane}.json; fi')
        assert not body.lstrip().startswith("{") or not json.loads(body).get("accepted"), (lane, body)
    app_routes(writer_node)
    uncertain = registrations(writer_node, 'a')
    assert len(uncertain) <= 1 and not registrations(writer_node, 'b')
    print('Registry rows after COMMIT / blocked INSERT loss:', len(uncertain), 0)
    rejoin(original, peer)
    assert registrations(original, 'a') == uncertain and not registrations(original, 'b')
    return uncertain


def before_reconciliation():
    # The test oracle, not A's caller, observes the sole committed epoch and run.
    for vm in controls:
        vm.succeed('systemctl stop hydra-reconcile-a hydra-reconcile-b')
    with subtest('Cut the primary at a waiting COMMIT and a separately blocked INSERT'):
        uncertain = interrupt_trigger_commit()
    retry_a = DemoRun(gateway, 'a', 'probe-a', force=True, expect_replay=bool(uncertain))
    b = DemoRun(mixed_delivery, 'b', 'probe-b', force=True)
    base = '/api/v1/jobsets/demo/a'
    body = json.dumps({'triggerId': 'probe-a', 'force': True})
    control.succeed(f'curl -fsS --max-time 10 -o /dev/null --json {shlex.quote(body)} http://localhost:8080{base}/trigger')
    observed, = gateway(base + '/runs', None)['runs']
    rows = {lane: registrations(writer_node, lane) for lane in lanes}
    assert all(len(values) == 1 for values in rows.values())
    assert not uncertain or rows['a'] == uncertain
    assert observed['id'] == retry_a.run_id == 1 and b.run_id == 1001
    assert observed['epoch'] == retry_a.epoch
    assert all(not initial_reports(writer_node, lane, patroni=True) for lane in lanes)

    def blocked():
        for vm in controls:
            vm.fail('systemctl is-active hydra-reconcile-a hydra-reconcile-b hydra-scheduler')

    original = fail_over(peer, blocked, acknowledged=True)
    app_routes(writer_node)
    assert all(not initial_reports(writer_node, lane, patroni=True) for lane in lanes)
    # Retry through the other gateway with only the original payload. Do
    # not reconstruct a run from the oracle, a latest row, or a new receipt.
    def other_gateway(path, payload):
        return request_from(peer, path, payload)

    a = DemoRun(other_gateway, 'a', 'probe-a', force=True, expect_replay=True)
    assert (a.epoch, a.run_id) == (observed['epoch'], observed['id'])
    a.request = gateway
    b.replay()
    assert all(registrations(writer_node, lane) == rows[lane] for lane in lanes)
    rejoin(original, peer)
    assert all(registrations(original, lane) == rows[lane] for lane in lanes)
    return {'a': a, 'b': b}


def stop_staging():
    for vm in controls:
        vm.succeed('systemctl stop nginx')
    for vm, _ in workers:
        # Distinguish no healthy backend from a dead proxy or a slow request.
        vm.wait_until_succeeds("curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "
                               f"{staging_url}/nix-cache-info | grep -x 503", timeout=timedelta(seconds=25))


def reject_transitive_input(placed, cold):
    # Pick a real input-addressed member shared by both derivations, not
    # the content-addressed .drv or a file directly named in the job.
    indirect = []
    for lane in lanes:
        drv = drvs[lane]
        closure = set(control.succeed(f'nix-store -qR {drv}').splitlines())
        direct = set(control.succeed(f'nix-store -q --references {drv}').splitlines())
        indirect.append(closure - direct - {drv})
    shared = sorted(set.intersection(*indirect))
    leaf = next(path for path in shared if '-glibc-' in path)
    info = leaf.split('/')[-1].split('-')[0] + '.narinfo'
    original = f'/var/lib/staging/{info}'
    control.fail(f"grep '^CA:' {original}")
    control.succeed(f"grep '^Sig: inputs-control:' {original}",
                    'umask 077; nix key generate-secret --key-name inputs-control > /run/other.key',
                    f"nix copy --to 'file:///tmp/other?secret-key=/run/other.key&compression=none' {leaf}",
                    f"grep '^Sig: inputs-control:' /tmp/other/{info}",
                    f"diff <(grep -v '^Sig:' {original}) <(grep -v '^Sig:' /tmp/other/{info})",
                    f'cp {original} /run/original')
    # Keep every archive and every other signature unchanged. Nix may
    # include signatures inherited from the image; retain only the test key.
    control.succeed(f"sed -i '/^Sig:/d' {original}",
                    f"grep '^Sig: inputs-control:' /tmp/other/{info} >>{original}")
    control.fail(f'cmp {original} /run/original')
    verify = ("nix --store file:///var/lib/staging --option narinfo-cache-positive-ttl 0 "
              "--option trusted-public-keys " + shlex.quote(staging_pub) +
              " store verify --no-contents --stdin")
    checks = [f'nix-store -qR {drvs[lane]} | {verify}' for lane in lanes]
    for command in checks:
        status, diagnostic = control.execute(command + ' 2>&1')
        assert status == 2 and f"path '{leaf}' is untrusted" in diagnostic, (status, diagnostic)
    for vm, _ in workers:
        control.fail(staged(control, info, client=vm))
    control.succeed('systemctl start nginx')
    for vm, _ in workers:
        # At least two separate lookups (recursive inventory, then trust
        # check) by this worker before making any independent client probe.
        fetched = staged(control, info, client=vm)
        control.wait_until_succeeds(f'test "$({fetched} | wc -l)" -ge 2', timeout=timedelta(seconds=65))
    stop_staging()
    for lane in lanes:
        control.succeed(staged(control, narinfo(lane)))
        control.fail(staged(control, archive(control, lane)))
        state = runs[lane].read()
        assert state['status'] != 'succeeded' and not any(b['status'] == 'succeeded' for b in state['builds']), state
    cold()
    assert sorted(launch_rows('true')) == placed
    for vm, _ in workers:
        assert invocation(vm) == actors[vm.name]
    control.succeed(f'cp /run/original {original}', *checks)


def before_claim():
    # The scheduler can reserve both advertised routes. Without the signed
    # inputs, preflight must not authorize the first launch on either one.
    retry(lambda _: len(launch_rows('s.held')) == 2, timeout=timedelta(seconds=60))
    placed = sorted(launch_rows('true'))
    print('Unclaimed placements:', placed)
    assert len(placed) == 2 and {r[3] for r in placed} == {'19', '20'}, placed
    assert all(r[2] == '0' and r[4:] == ['t', '', '', ''] for r in placed), placed
    reports = retained_reports(writer_node)

    def cold():
        for vm, _ in workers:
            vm.fail(busy)
            for lane in lanes:
                vm.succeed(f'test ! -e {drvs[lane]}', f'test ! -e {outputs[lane]}')

    original = fail_over(peer, cold)
    assert sorted(launch_rows('true')) == placed
    assert retained_reports(writer_node) == reports
    app_routes(writer_node)
    rejoin(original, peer)
    cold()
    assert sorted(launch_rows('true')) == placed
    with subtest('Reject a transitive input signed by a different key of the same name before either claim'):
        reject_transitive_input(placed, cold)
    with subtest('A healthy staging endpoint with missing derivations cannot authorize launch'):
        # Keep the signed advertisements but withhold the actual archives.
        # A missing narinfo can be negatively cached across backend switches.
        archives = [archive(control, lane) for lane in lanes]
        assert len(set(archives)) == 2
        for path in archives:
            control.succeed(f'mv /var/lib/staging/{path} /run/')
            control.fail(staged(control, path, status=404))
            peer.fail(staged(peer, path))
        control.succeed('systemctl start nginx')
        for vm, _ in workers:
            vm.wait_until_succeeds(f'curl -fsS {staging_url}/nix-cache-info', timeout=timedelta(seconds=30))
        for path in archives:
            control.wait_until_succeeds(staged(control, path, status=404), timeout=timedelta(seconds=60))
        stop_staging()
        cold()
        assert sorted(launch_rows('true')) == placed
        for run in runs.values():
            state = run.read()
            assert state['status'] != 'succeeded' and not any(b['status'] == 'succeeded' for b in state['builds']), state
        for path in archives:
            control.succeed(f"mv /run/{path.split('/')[-1]} /var/lib/staging/{path}")
        peer.succeed('systemctl start nginx')
    return placed


def archive(server, lane):
    path = server.succeed(f"sed -n 's/^URL: //p' /var/lib/staging/{narinfo(lane)}").strip()
    assert re.fullmatch(r'nar/[a-z0-9]+[.]nar', path), path
    return path


def confirm_alternate_imports():
    control.fail('systemctl is-active nginx')
    fetched_by = set()
    for lane in lanes:
        owners = [vm for vm, _ in workers if vm.execute(f'test -e {drvs[lane]}')[0] == 0]
        vm, = owners
        path = archive(peer, lane)
        control.succeed(staged(control, path, status=404, client=vm))
        peer.succeed(staged(peer, path, client=vm))
        assert invocation(vm) == actors[vm.name]
        fetched_by.add(vm.name)
    assert fetched_by == set(actors), fetched_by
    control.succeed('systemctl start nginx')


def strand_election_lock(victim, survivor, charged):
    # Neither host timer is running. Hold the singleton that Election.acquire
    # must update, through the *restored* role and its own TLS writer proxy.
    # No changes to a ledger row or to the survivor's unit or socket timeout.
    hold = r"""BEGIN;
      SET LOCAL application_name='stranded-controller';
      SELECT epoch FROM hydra_resource_reserved.warm_fleet FOR UPDATE;
      \! sleep 120
      ROLLBACK;"""
    victim.succeed(f'printf %s {shlex.quote(hold)} >/run/hold.sql',
                   'systemd-run --unit=stranded-controller --setenv=PATH=/run/current-system/sw/bin:/bin '
                   f'--setenv=PGSERVICEFILE={directory}/pg.conf '
                   '$(command -v psql) -Xqw -v ON_ERROR_STOP=1 -d service=managed -f /run/hold.sql')
    managed = local_db.replace('-d postgres', '-d managed') + ' -c '
    holder = ("SELECT pid FROM pg_stat_activity WHERE application_name='stranded-controller' "
              "AND usename='hydra_control' AND datname='managed' AND state='idle in transaction'")
    backend = writer_node.wait_until_succeeds(managed + shlex.quote(holder) + ' | grep -Ex "[0-9]+"',
                                              timeout=timedelta(seconds=12)).strip()
    assert backend.isdecimal(), backend
    epoch = managed + "'SELECT epoch FROM hydra_resource_reserved.warm_fleet'"
    before = int(writer_node.succeed(epoch))
    ip = infra.succeed(f"getent ahostsv4 {survivor.name} | head -1 | cut -d' ' -f1").strip()
    survivor.succeed('rm -f /run/host-pass.json', 'systemctl start --no-block hydra-host-group')
    waiting = ("SELECT a.pid FROM pg_stat_activity a JOIN pg_locks l USING(pid) "
               "WHERE a.datname='managed' AND a.usename='hydra_control' "
               f"AND a.client_addr='{ip}' AND {backend}=ANY(pg_blocking_pids(a.pid)) "
               "AND l.relation='hydra_resource_reserved.warm_fleet'::regclass "
               "AND l.mode='RowExclusiveLock' AND l.granted")
    blocked = writer_node.wait_until_succeeds(managed + shlex.quote(waiting) + ' | grep -Ex "[0-9]+"',
                                              timeout=timedelta(seconds=12)).strip()
    assert blocked.isdecimal(), blocked
    survivor.succeed('test ! -s /run/host-pass.json && test $(systemctl is-active hydra-host-group) = activating')
    assert sorted(launch_rows('s.held')) == charged
    start = time.monotonic()
    victim.crash()
    # Observe the original oneshot; never issue another start to rescue it.
    survivor.wait_until_succeeds('test $(systemctl is-active hydra-host-group) = inactive', timeout=timedelta(seconds=26))
    survivor.succeed('test $(systemctl show -p Result --value hydra-host-group) = success')
    report = json.loads(survivor.succeed('cat /run/host-pass.json'))
    assert report['elected'] is True and int(report['epoch']) == before + 1 == int(writer_node.succeed(epoch)), report
    assert not writer_node.succeed(managed + shlex.quote(f'SELECT pid FROM pg_stat_activity WHERE pid={backend}')).strip()
    for name, m in members(report).items():
        held(m, actors[name])
    assert sorted(launch_rows('s.held')) == charged
    print(f'Host election {before} -> {before + 1}: backend {blocked} blocked by {backend}, '
          f'one successful pass after controller crash in {time.monotonic() - start:.2f}s; original claims', flush=True)


def lose_cache_acknowledgements(charged):
    # Keep the original writer down for publication and settlement. Observe
    # the *successful* PUT at Garage, not merely a local file or a request.
    objects = {lane: outputs[lane].split('/')[-1].split('-')[0] + '.narinfo' for lane in lanes}
    for info in objects.values():
        infra.succeed(f'hydra-k3s-garage check-receiver-missing {info}',
                      f'touch /run/cache-faults/{info}')
    infra.succeed(f'garage bucket allow {GARAGE_BUCKET} --key publisher --write')
    metadata = {}
    observers = {}
    clients = set()
    for lane, info in objects.items():
        # Read directly at the backend, using the *receiver's* credentials.
        gate = '/run/cache-faults/' + info.removesuffix('.narinfo') + '.dropped'
        infra.wait_until_succeeds(f'test -s {gate}', timeout=timedelta(seconds=90))
        ip = infra.succeed(f'cat {gate}').strip()
        vm, = [vm for vm, _ in workers if vm.execute(f'test -e {outputs[lane]}')[0] == 0]
        assert ip == infra.succeed(f"getent ahostsv4 {vm.name} | head -1 | cut -d' ' -f1").strip()
        clients.add(ip)
        log = f"journalctl -u cache-relay -o cat | grep -F ' /{GARAGE_BUCKET}/{info}'"
        infra.succeed(f"{log} | grep -F 'discarded 200 {ip} PUT '")
        infra.wait_until_succeeds(f"{log} | grep -F 'withheld retry {ip} '", timeout=timedelta(seconds=60))
        meta = infra.succeed(f'hydra-k3s-garage read-receiver {info}')
        assert f'StorePath: {outputs[lane]}' in meta.splitlines() and 'Sig: artifacts-1:' in meta, meta
        metadata[info] = meta
        observers[info] = (log, ip)
        assert invocation(vm) == actors[vm.name]
    assert len(clients) == 2 and sorted(launch_rows('true')) == charged
    for run in runs.values():
        state = run.read()
        assert state['status'] != 'succeeded' and not any(b['status'] == 'succeeded' for b in state['builds']), state
    for info in metadata:
        infra.succeed(f'rm /run/cache-faults/{info}')
    for info, (log, ip) in observers.items():
        path = f'/{GARAGE_BUCKET}/{info}'
        retry(lambda _: publication_retried(infra.succeed(log), ip, path), timeout=timedelta(seconds=75))
        assert not publication_retried(infra.succeed(log + " | grep -v '^forwarded 200 '"), ip, path)
    return metadata


def crash_writer(while_building):
    if while_building:
        app_routes(writer_node)
    reports = retained_reports(writer_node)
    charged = sorted(launch_rows('true'))
    print('Original charges:', charged)
    assert len(charged) == 2 and {r[6] for r in charged} == set(actors.values()), charged
    assert all(r[2] == '0' and r[4:6] == ['t', 'claimed'] for r in charged), charged

    processes = {}

    def at_cut():
        for vm, _ in workers:
            if while_building:
                pid = vm.succeed(busy).strip()
                assert pid.isdecimal() and processes.setdefault(vm.name, pid) == pid, (vm.name, processes, pid)
            else:
                vm.fail(busy)
                vm.succeed(f"test -e {outputs['a']} || test -e {outputs['b']}")

    original = fail_over(active, at_cut)
    assert retained_reports(writer_node) == reports
    assert sorted(launch_rows('true')) == charged
    for host in controls if while_building else [active]:
        host.wait_until_succeeds('hydra-fleet-ready', timeout=timedelta(seconds=80))
    for vm, _ in workers:
        assert invocation(vm) == actors[vm.name]
    for name, m in inspect_group().items():
        held(m, actors[name])
        assert m['live'] == actors[name] and m['directoryRevision'] == 1, m
    if while_building:
        app_routes(writer_node)
        admin.succeed(operator_cmd + 'verify')
    return original, reports, charged


def rejoin_writer(original, reports, charged):
    # Recovery must have finished with the original writer *offline*.
    assert retained_reports(writer_node) == reports
    # A successful GET can precede the worker's retirement, join evidence
    # and release. Observe both claims in one snapshot on the promoted node.
    stages = [('t', 'claimed', ''), ('t', 'retired-claimed', ''),
              ('t', 'retired-claimed', 'whole-action-joined'),
              ('f', 'retired-claimed', 'whole-action-joined')]
    previous = [0] * len(charged)

    def joined(_):
        rows = sorted(launch_rows('true'))
        for i, (old, new) in enumerate(zip(charged, rows, strict=True)):
            assert old[:4] == new[:4] and old[6] == new[6], (old, new)
            state = (new[4], new[5], new[7])
            assert state in stages[previous[i]:], (previous[i], new)
            previous[i] = stages.index(state)
        print('Original claim retirement stages:', previous, flush=True)
        return all(stage == len(stages) - 1 for stage in previous)

    retry(joined, timeout=timedelta(seconds=60))
    assert not launch_rows('s.held') and retained_reports(writer_node) == reports
    rejoin(original, active)
    assert retained_reports(original) == reports
    for run in runs.values():
        run.replay()


def evaluation_prefix(node, run_id, before):
    # A cursor can advance during promotion. Look up the same immutable row
    # by grant and ordinal, not the latest page or the current evaluator.
    sql = ("SELECT r.generation,r.operation,encode(r.report,'hex') "
           "FROM hydra_resource_reserved.report_rows r "
           "LEFT JOIN hydra_resource_reserved.report_successors s USING(request_id,generation) "
           f"WHERE r.request_id={run_id} AND r.ordinal=0 AND r.operation IS DISTINCT FROM s.successor")
    cmd = local_db.replace('-d postgres', '-d ledger_a')
    prefix, = node.succeed(f'{cmd} -c {shlex.quote(sql)}').splitlines()
    journal, = initial_reports(node, 'a', patroni=True) - before['a']
    raw = journal.split('|')[-1]
    assert raw == prefix.split('|')[-1], (prefix, journal)
    assert json.loads(bytes.fromhex(raw))['attrPath'] == ['ci', 'a_prefix']
    return prefix, journal


def crash_during_evaluation(run_id, before):
    # Cut the DB first, while the real Iets child is still evaluating and
    # the ledger has only the prefix. Then kill its host so the original
    # process cannot supply a missing report to the newly promoted writer.
    prefix = evaluation_prefix(writer_node, run_id, before)
    process = evaluator1.process
    assert process is not None and process.poll() is None
    pid = evaluator1.succeed('pgrep -u hydra-fleet -x iets').strip()
    assert pid.isdecimal(), pid

    def running():
        evaluator1.succeed(f'test "$(readlink /proc/{pid}/exe)" = {iets}')
        if writer_node.process is not None and writer_node.process.poll() is None:
            query = ("SELECT frontier, total IS NULL FROM hydra_resource_reserved.report_cursor "
                     f"WHERE request_id={run_id}")
            assert dba(f'psql -XqAtw -d ledger_a -c {shlex.quote(query)}').strip() == '1|t'

    original = fail_over(active, running, after_cut=evaluator1.crash)
    assert process.poll() is not None
    assert evaluation_prefix(writer_node, run_id, before) == prefix
    active.wait_until_succeeds('hydra-fleet-ready', timeout=timedelta(seconds=80))
    return original, prefix


def pause_original(vm, run, before):
    # The controller must discover an *unresponsive* peer. Freeze its
    # whole unit (including Iets), not the network or PostgreSQL. Prove
    # the same invocation with the same live producer returns later.
    unit = 'hydra-evaluator.service'
    vm.succeed(f'systemctl freeze {unit}')
    pid = vm.succeed('pgrep -u hydra-fleet -x iets').strip()
    assert pid.isdecimal(), pid
    identity = f'systemctl show -p InvocationID --value {unit}'
    invocation_id = vm.succeed(identity).strip()
    assert re.fullmatch('[0-9a-f]{32}', invocation_id)

    def frozen():
        vm.succeed(f'test "$(systemctl show -p FreezerState --value {unit})" = frozen',
                   f'grep -Fx 0::$(systemctl show -p ControlGroup --value {unit}) /proc/{pid}/cgroup',
                   f'test "$(readlink /proc/{pid}/exe)" = {iets}')
        assert vm.succeed(identity).strip() == invocation_id

    frozen()
    prefix = evaluation_prefix(writer_node, run.run_id, before)

    def sql(db, query):
        return dba(f'psql -XqAtw -v ON_ERROR_STOP=1 -d {db} -c {shlex.quote(query)}')

    def visible():
        run.replay()
        state = run.read()
        [build] = state['builds']
        assert state['status'] == state['evaluation']['status'] == build['status'] == 'succeeded', state
        assert build['selection'] == SELECTION and build['derivationPath'] == drvs['resumed'], build
        assert build['reportedPath'] == run.output == outputs['resumed']
        issue = f'hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover.json {run.trigger_id}'
        receipt = json.loads(receiver.succeed(issue))
        assert receipt['status'] == 'skipped' and receipt['path'] == run.output
        return receipt

    def resume(settled):
        frozen()
        assert evaluation_prefix(writer_node, run.run_id, before) == prefix
        winners = sql('managed', _WINNERS)
        receipt = visible()
        vm.succeed(f'systemctl thaw {unit}')
        query = ('SELECT next_ordinal FROM hydra_evaluation_journal.attempts '
                 f'WHERE invocation={run.run_id} AND number=0 AND outcome IS NOT NULL')

        def sealed(_):
            assert vm.process is not None and vm.process.poll() is None, 'original evaluator VM exited after thaw'
            return sql('journal_a', query).strip() == '2'

        retry(sealed, timeout=timedelta(seconds=150))
        assert vm.succeed(identity).strip() == invocation_id
        assert visible() == receipt
        exact_late_seal(settled, read_evidence(sql), run.lane, run.run_id,
                        accepted=drvs['resumed'], conflict=drvs['interrupted'])
        assert sql('managed', _WINNERS) == winners
        print('H8: late conflicting Iets seal after cold recovery; exact child, holds, winning builds and receiver unchanged')

    return resume
