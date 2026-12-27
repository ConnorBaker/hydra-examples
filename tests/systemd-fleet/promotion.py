import json
import re
import shlex
import time
from datetime import timedelta

from artifacts import _WINNERS
from late_report import exact_late_seal
from patroni import local_db
from rescue import initial_reports
from runner import SELECTION, DemoRun
from settlement import publication_retried, read_evidence

from .setup import (
    BUSY,
    DIRECTORY,
    OPERATOR_CMD,
    STATE_DIR,
    Fleet,
    held,
    request_from,
    staged,
)


def writer_tunnel(fleet: Fleet, via):
    # An authenticated path from the operator via a pinned controller's loopback proxy.
    # No credentials in the forward; libpq verifies the logical writer name.
    if fleet.db_nodes:
        assert via in fleet.controls
        fleet.admin.succeed(
            "systemctl stop writer-tunnel.service 2>/dev/null || :",
            f"systemd-run --unit=writer-tunnel --collect --working-directory={STATE_DIR} "
            "$(command -v ssh) -NT -F /dev/null -o ExitOnForwardFailure=yes -o BatchMode=yes "
            "-o IdentitiesOnly=yes -i identity -o StrictHostKeyChecking=yes -o UserKnownHostsFile=known_hosts "
            f"-o GlobalKnownHostsFile=/dev/null -L 127.0.0.1:5432:127.0.0.1:5432 root@{via.name}",
        )
        fleet.admin.wait_for_open_port(5432, timeout=timedelta(seconds=25))


def check_proxy(fleet: Fleet, vm, command, leader, *, identity=None):
    query = 'host(inet_server_addr()), pg_is_in_recovery(), ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()'
    expected = fleet.db_addresses[leader.name] + '|f|t'
    if identity:
        query = 'current_database(),current_user,' + query
        expected = '|'.join((*identity, expected))
    sql = shlex.quote("SELECT " + query)
    vm.wait_until_succeeds(f"{command} -c {sql} | grep -Fx {shlex.quote(expected)}", timeout=timedelta(seconds=60))


def app_routes(fleet: Fleet, leader):
    journals = {vm.name: 'journal_' + lane for lane, vm in fleet.listeners}
    for vm in fleet.applications:
        service = journals.get(vm.name, 'managed')
        cmd = f'PGSERVICEFILE={DIRECTORY}/pg.conf PGCONNECT_TIMEOUT=3 psql -XqAtw -d service={service}'
        if vm.name in journals:
            login = 'hydra_eval_' + service.removeprefix('journal_')
        else:
            login = 'hydra_control' if vm in fleet.controls else 'hydra_worker'
        check_proxy(fleet, vm, cmd, leader, identity=(service, login))


def retained_reports(fleet: Fleet, node):
    # Compare the complete journal and matching ledger reports, not just
    # authority IDs, run counts or one prefix. Only the first pair exists.
    reports = {}
    for lane in fleet.lanes:
        for db, query in [
            (
                f'journal_{lane}',
                "SELECT invocation,number,ordinal,encode(report,'hex') FROM hydra_evaluation_journal.reports ORDER BY 1,2,3",
            ),
            (
                f'ledger_{lane}',
                "SELECT request_id,generation,operation,ordinal,encode(name,'hex'),encode(report,'hex') "
                "FROM hydra_resource_reserved.report_rows ORDER BY 1,2,3,4",
            ),
        ]:
            cmd = local_db.replace('-d postgres', f'-d {db}')
            rows = node.succeed(f'{cmd} -c {shlex.quote(query)}').splitlines()
            assert rows and all(r.split('|')[-1] for r in rows), db
            if db.startswith('ledger'):
                assert {int(r.split('|')[0]) for r in rows} == {fleet.runs[lane].run_id}, db
            reports[db] = rows
    return reports


def replay_position(candidate):
    # A power cut can leave a partial WAL tail. Record rather than bypass
    # the upstream promotion guard, even in the negative case.
    sql = "SELECT pg_is_in_recovery(),pg_is_wal_replay_paused(),pg_last_wal_replay_lsn(),pg_last_wal_receive_lsn()"
    print(
        f'{candidate.name} recovery|paused|replay|received:',
        candidate.succeed(f'{local_db} -c {shlex.quote(sql)}').strip(),
        flush=True,
    )


def complete_boundary(fleet: Fleet, original, candidate):
    # Controlled ablation for H7, ONLY after the acknowledged registration.
    # The writer can send a complete WAL page ending mid-record even after
    # all client work has committed. Require an observed complete frontier
    # for this cut. Never change the promotion predicate on any candidate.
    assert candidate.name in fleet.db_nodes
    query = (
        "WITH fence AS MATERIALIZED (SELECT pg_current_wal_insert_lsn() AS inserted) "
        "SELECT inserted FROM fence, pg_stat_replication WHERE sync_state='sync' "
        f"AND application_name='{candidate.name}' AND state='streaming' "
        "AND pg_current_wal_flush_lsn() >= inserted AND replay_lsn >= inserted"
    )
    lsn = original.wait_until_succeeds(
        f'{local_db} -c {shlex.quote(query)} | grep -Ex "[0-9A-F]+/[0-9A-F]+"', timeout=timedelta(seconds=45)
    ).strip()
    print('Acknowledged cut: synchronous replay through writer insertion point', lsn, flush=True)


def fail_over(fleet: Fleet, probe, at_cut, *, after_cut=None, acknowledged=False):
    # The callback samples the boundary *after* readiness, immediately
    # before and after cutting power. Do not time a crash from a sleep.
    original, candidate = fleet.live_writer(probe)
    assert original == fleet.writer_node
    proc = original.process
    assert proc is not None and proc.poll() is None
    print(f'Crashing {original.name}, named standby {candidate.name}')
    replay_position(candidate)
    at_cut()
    if acknowledged:
        complete_boundary(fleet, original, candidate)
    original.crash()
    assert proc.poll() is not None
    at_cut()
    if after_cut is not None:
        after_cut()
    replay_position(candidate)
    fleet.writer_node, synchronous = fleet.live_writer(probe, original.name)
    assert fleet.writer_node == candidate and synchronous != original
    return original


def rejoin(fleet: Fleet, original, probe):
    original.start()
    original.wait_for_unit('patroni.service')
    # A returning process can already stream WAL before its etcd member is
    # healthy. Demand all three linearizable health probes before a new cut.
    for ip in fleet.db_addresses.values():
        original.wait_until_succeeds(
            f"curl -fsS --max-time 3 http://{ip}:2379/health | grep -Eq '\"health\":[[:space:]]*\"true\"'",
            timeout=timedelta(seconds=90),
        )
    # The read-only flag alone does not show that a replica has caught up.
    # Require a post-promotion WAL position and confirm streaming at both ends.
    lsn = fleet.writer_node.succeed(local_db + " -c 'SELECT pg_current_wal_flush_lsn()'").strip()
    assert re.fullmatch('[A-F0-9]+/[A-F0-9]+', lsn), lsn
    check = (
        "SELECT pg_is_in_recovery() AND current_setting('transaction_read_only')='on' "
        f"AND pg_last_wal_replay_lsn()>='{lsn}'::pg_lsn "
        "AND EXISTS (SELECT FROM pg_stat_wal_receiver WHERE status='streaming')"
    )
    original.wait_until_succeeds(f'{local_db} -c {shlex.quote(check)} | grep -x t', timeout=timedelta(seconds=150))
    assert 'read-only' in original.fail(local_db + " -c 'CREATE TABLE rejoin_probe(n int)' 2>&1")
    streaming = "SELECT count(*) FROM pg_stat_replication WHERE state='streaming'"
    fleet.writer_node.wait_until_succeeds(f'{local_db} -c {shlex.quote(streaming)} | grep -x 2', timeout=timedelta(seconds=60))
    assert fleet.live_writer(probe)[0] == fleet.writer_node
    # A hard stop has previously left a local Patroni cache undecodable.
    # Check the file itself after recovery, without printing its contents.
    cache_ok = (
        "WITH cfg AS (SELECT pg_read_file('patroni.dynamic.json')::jsonb AS c) "
        "SELECT (c->>'synchronous_mode_strict')::bool AND "
        "c#>>'{postgresql,parameters,synchronous_commit}'='remote_apply' FROM cfg"
    )
    original.wait_until_succeeds(f'{local_db} -c {shlex.quote(cache_ok)} | grep -x t', timeout=timedelta(seconds=60))


def registrations(node, lane):
    # Keep the exact scope, trigger, submission and binding, not just counts.
    sql = (
        "SELECT invocation, encode(scope,'hex'), encode(trigger_id,'hex'), "
        "encode(submission,'hex'), encode(binding,'hex') "
        "FROM hydra_jobset_run_registry.runs ORDER BY invocation"
    )
    cmd = local_db.replace('-d postgres', f'-d source_{lane}')
    return node.succeed(f'{cmd} -c {shlex.quote(sql)}').splitlines()


def interrupt_trigger_commit(fleet: Fleet):
    # Block the real INSERTs with table locks. B is the known-aborted control.
    # On A release the lock but briefly pause the synchronous WAL receiver so
    # COMMIT cannot return. No changes to synchronous_commit or Hydra tables.
    # The promoted standby may or may not have the unacknowledged A row.
    original, candidate = fleet.live_writer(fleet.peer)
    assert original == fleet.writer_node
    callers = {"a": fleet.control, "b": fleet.peer}
    backend = {}
    for lane in fleet.lanes:
        assert not registrations(original, lane)
        script = f"""BEGIN;
        SET application_name = 'hold-{lane}';
        LOCK TABLE hydra_jobset_run_registry.runs IN SHARE MODE;
        SELECT pg_sleep(90);
        ROLLBACK;
        """
        original.succeed(
            f'systemd-run --unit=hold-{lane} $(command -v psql) -Xqw -v ON_ERROR_STOP=1 '
            f'-h /var/lib/patroni -U postgres -d source_{lane} -c {shlex.quote(script)}'
        )
        holder = f"SELECT pid FROM pg_stat_activity WHERE application_name='hold-{lane}' AND wait_event='PgSleep'"
        original.wait_until_succeeds(f'{local_db} -c {shlex.quote(holder)} | grep -Ex "[0-9]+"', timeout=timedelta(seconds=15))
        payload = json.dumps({'triggerId': f'probe-{lane}', 'force': True})
        # Keep the first client asynchronous. There must not be a receipt
        # until after the cut; a response error is not a commit oracle.
        callers[lane].succeed(
            f'systemd-run --unit=trigger-{lane} $(command -v curl) -sS --max-time 75 '
            f'--output /run/trigger-{lane}.json --json {shlex.quote(payload)} '
            f'http://localhost:8080/api/v1/jobsets/demo/{lane}/trigger'
        )
        blocked = (
            f"SELECT pid FROM pg_stat_activity WHERE datname='source_{lane}' AND usename='hydra_control' "
            f"AND ({holder}) = ANY(pg_blocking_pids(pid)) AND query LIKE '%register_run(%'"
        )
        original.wait_until_succeeds(f'{local_db} -c {shlex.quote(blocked)} | grep -Ex "[0-9]+"', timeout=timedelta(seconds=15))
        backend[lane] = original.succeed(f'{local_db} -c {shlex.quote(blocked)}').strip()
        assert backend[lane].isdecimal()
    assert fleet.live_writer(fleet.peer) == (original, candidate)
    wal = candidate.succeed(local_db + " -c \"SELECT pid FROM pg_stat_wal_receiver WHERE status='streaming'\"").strip()
    assert wal.isdecimal()
    # Recheck *the same* client PIDs in a single sample, not an unrelated
    # backend's SyncRep wait. psql submits COMMIT as a separate statement.
    check = (
        "SELECT count(*) FROM pg_stat_activity WHERE state='active' AND ("
        f"(pid={backend['a']} AND wait_event='SyncRep' AND query LIKE 'COMMIT%') OR "
        f"(pid={backend['b']} AND wait_event_type='Lock' AND query LIKE '%register_run(%'))"
    )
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
    fleet.writer_node, synchronous = fleet.live_writer(fleet.peer, original.name)
    assert fleet.writer_node == candidate and synchronous != original
    for lane, caller in callers.items():
        caller.wait_until_fails(f'systemctl is-active trigger-{lane}', timeout=timedelta(seconds=80))
        body = caller.succeed(f'if test -s /run/trigger-{lane}.json; then cat /run/trigger-{lane}.json; fi')
        assert not body.lstrip().startswith("{") or not json.loads(body).get("accepted"), (lane, body)
    app_routes(fleet, fleet.writer_node)
    uncertain = registrations(fleet.writer_node, 'a')
    assert len(uncertain) <= 1 and not registrations(fleet.writer_node, 'b')
    print('Registry rows after COMMIT / blocked INSERT loss:', len(uncertain), 0)
    rejoin(fleet, original, fleet.peer)
    assert registrations(original, 'a') == uncertain and not registrations(original, 'b')
    return uncertain


def before_reconciliation(fleet: Fleet):
    # The test oracle, not A's caller, observes the sole committed epoch and run.
    for vm in fleet.controls:
        vm.succeed('systemctl stop hydra-reconcile-a hydra-reconcile-b')
    with fleet.machines.subtest('Cut the primary at a waiting COMMIT and a separately blocked INSERT'):
        uncertain = interrupt_trigger_commit(fleet)
    retry_a = DemoRun(fleet.gateway, 'a', 'probe-a', force=True, expect_replay=bool(uncertain))
    b = DemoRun(fleet.mixed_delivery, 'b', 'probe-b', force=True)
    base = '/api/v1/jobsets/demo/a'
    body = json.dumps({'triggerId': 'probe-a', 'force': True})
    fleet.control.succeed(f'curl -fsS --max-time 10 -o /dev/null --json {shlex.quote(body)} http://localhost:8080{base}/trigger')
    (observed,) = fleet.gateway(base + '/runs', None)['runs']
    rows = {lane: registrations(fleet.writer_node, lane) for lane in fleet.lanes}
    assert all(len(values) == 1 for values in rows.values())
    assert not uncertain or rows['a'] == uncertain
    assert observed['id'] == retry_a.run_id == 1 and b.run_id == 1001
    assert observed['epoch'] == retry_a.epoch
    assert all(not initial_reports(fleet.writer_node, lane, patroni=True) for lane in fleet.lanes)

    def blocked():
        for vm in fleet.controls:
            vm.fail('systemctl is-active hydra-reconcile-a hydra-reconcile-b hydra-scheduler')

    original = fail_over(fleet, fleet.peer, blocked, acknowledged=True)
    app_routes(fleet, fleet.writer_node)
    assert all(not initial_reports(fleet.writer_node, lane, patroni=True) for lane in fleet.lanes)

    # Retry through the other gateway with only the original payload. Do
    # not reconstruct a run from the oracle, a latest row, or a new receipt.
    def other_gateway(path, payload):
        return request_from(fleet.peer, path, payload)

    a = DemoRun(other_gateway, 'a', 'probe-a', force=True, expect_replay=True)
    assert (a.epoch, a.run_id) == (observed['epoch'], observed['id'])
    a.request = fleet.gateway
    b.replay()
    assert all(registrations(fleet.writer_node, lane) == rows[lane] for lane in fleet.lanes)
    rejoin(fleet, original, fleet.peer)
    assert all(registrations(original, lane) == rows[lane] for lane in fleet.lanes)
    return {'a': a, 'b': b}


def stop_staging(fleet: Fleet):
    for vm in fleet.controls:
        vm.succeed('systemctl stop nginx')
    for vm, _ in fleet.workers:
        # Distinguish no healthy backend from a dead proxy or a slow request.
        vm.wait_until_succeeds(
            f"curl -sS -o /dev/null -w '%{{http_code}}' --max-time 5 {fleet.staging_url}/nix-cache-info | grep -x 503",
            timeout=timedelta(seconds=25),
        )


def reject_transitive_input(fleet: Fleet, placed, cold):
    # Pick a real input-addressed member shared by both derivations, not
    # the content-addressed .drv or a file directly named in the job.
    indirect = []
    for lane in fleet.lanes:
        drv = fleet.drvs[lane]
        closure = set(fleet.control.succeed(f'nix-store -qR {drv}').splitlines())
        direct = set(fleet.control.succeed(f'nix-store -q --references {drv}').splitlines())
        indirect.append(closure - direct - {drv})
    shared = sorted(set.intersection(*indirect))
    leaf = next(path for path in shared if '-glibc-' in path)
    info = leaf.split('/')[-1].split('-')[0] + '.narinfo'
    original = f'/var/lib/staging/{info}'
    fleet.control.fail(f"grep '^CA:' {original}")
    fleet.control.succeed(
        f"grep '^Sig: inputs-control:' {original}",
        'umask 077; nix key generate-secret --key-name inputs-control > /run/other.key',
        f"nix copy --to 'file:///tmp/other?secret-key=/run/other.key&compression=none' {leaf}",
        f"grep '^Sig: inputs-control:' /tmp/other/{info}",
        f"diff <(grep -v '^Sig:' {original}) <(grep -v '^Sig:' /tmp/other/{info})",
        f'cp {original} /run/original',
    )
    # Keep every archive and every other signature unchanged. Nix may
    # include signatures inherited from the image; retain only the test key.
    fleet.control.succeed(f"sed -i '/^Sig:/d' {original}", f"grep '^Sig: inputs-control:' /tmp/other/{info} >>{original}")
    fleet.control.fail(f'cmp {original} /run/original')
    verify = (
        "nix --store file:///var/lib/staging --option narinfo-cache-positive-ttl 0 "
        "--option trusted-public-keys " + shlex.quote(fleet.staging_pub) + " store verify --no-contents --stdin"
    )
    checks = [f'nix-store -qR {fleet.drvs[lane]} | {verify}' for lane in fleet.lanes]
    for command in checks:
        status, diagnostic = fleet.control.execute(command + ' 2>&1')
        assert status == 2 and f"path '{leaf}' is untrusted" in diagnostic, (status, diagnostic)
    for vm, _ in fleet.workers:
        fleet.control.fail(staged(fleet.control, info, client=vm))
    fleet.control.succeed('systemctl start nginx')
    for vm, _ in fleet.workers:
        # At least two separate lookups (recursive inventory, then trust
        # check) by this worker before making any independent client probe.
        fetched = staged(fleet.control, info, client=vm)
        fleet.control.wait_until_succeeds(f'test "$({fetched} | wc -l)" -ge 2', timeout=timedelta(seconds=65))
    stop_staging(fleet)
    for lane in fleet.lanes:
        fleet.control.succeed(staged(fleet.control, fleet.narinfo(lane)))
        fleet.control.fail(staged(fleet.control, archive(fleet, fleet.control, lane)))
        state = fleet.runs[lane].read()
        assert state['status'] != 'succeeded' and not any(b['status'] == 'succeeded' for b in state['builds']), state
    cold()
    assert sorted(fleet.launch_rows('true')) == placed
    for vm, _ in fleet.workers:
        assert fleet.invocation(vm) == fleet.actors[vm.name]
    fleet.control.succeed(f'cp /run/original {original}', *checks)


def before_claim(fleet: Fleet):
    # The scheduler can reserve both advertised routes. Without the signed
    # inputs, preflight must not authorize the first launch on either one.
    fleet.machines.retry(lambda _: len(fleet.launch_rows('s.held')) == 2, timeout=timedelta(seconds=60))
    placed = sorted(fleet.launch_rows('true'))
    print('Unclaimed placements:', placed)
    assert len(placed) == 2 and {r[3] for r in placed} == {'19', '20'}, placed
    assert all(r[2] == '0' and r[4:] == ['t', '', '', ''] for r in placed), placed
    reports = retained_reports(fleet, fleet.writer_node)

    def cold():
        for vm, _ in fleet.workers:
            vm.fail(BUSY)
            for lane in fleet.lanes:
                vm.succeed(f'test ! -e {fleet.drvs[lane]}', f'test ! -e {fleet.outputs[lane]}')

    original = fail_over(fleet, fleet.peer, cold)
    assert sorted(fleet.launch_rows('true')) == placed
    assert retained_reports(fleet, fleet.writer_node) == reports
    app_routes(fleet, fleet.writer_node)
    rejoin(fleet, original, fleet.peer)
    cold()
    assert sorted(fleet.launch_rows('true')) == placed
    with fleet.machines.subtest('Reject a transitive input signed by a different key of the same name before either claim'):
        reject_transitive_input(fleet, placed, cold)
    with fleet.machines.subtest('A healthy staging endpoint with missing derivations cannot authorize launch'):
        # Keep the signed advertisements but withhold the actual archives.
        # A missing narinfo can be negatively cached across backend switches.
        archives = [archive(fleet, fleet.control, lane) for lane in fleet.lanes]
        assert len(set(archives)) == 2
        for path in archives:
            fleet.control.succeed(f'mv /var/lib/staging/{path} /run/')
            fleet.control.fail(staged(fleet.control, path, status=404))
            fleet.peer.fail(staged(fleet.peer, path))
        fleet.control.succeed('systemctl start nginx')
        for vm, _ in fleet.workers:
            vm.wait_until_succeeds(f'curl -fsS {fleet.staging_url}/nix-cache-info', timeout=timedelta(seconds=30))
        for path in archives:
            fleet.control.wait_until_succeeds(staged(fleet.control, path, status=404), timeout=timedelta(seconds=60))
        stop_staging(fleet)
        cold()
        assert sorted(fleet.launch_rows('true')) == placed
        for run in fleet.runs.values():
            state = run.read()
            assert state['status'] != 'succeeded' and not any(b['status'] == 'succeeded' for b in state['builds']), state
        for path in archives:
            fleet.control.succeed(f"mv /run/{path.split('/')[-1]} /var/lib/staging/{path}")
        fleet.peer.succeed('systemctl start nginx')
    return placed


def archive(fleet: Fleet, server, lane):
    path = server.succeed(f"sed -n 's/^URL: //p' /var/lib/staging/{fleet.narinfo(lane)}").strip()
    assert re.fullmatch(r'nar/[a-z0-9]+[.]nar', path), path
    return path


def confirm_alternate_imports(fleet: Fleet):
    fleet.control.fail('systemctl is-active nginx')
    fetched_by = set()
    for lane in fleet.lanes:
        owners = [vm for vm, _ in fleet.workers if vm.execute(f'test -e {fleet.drvs[lane]}')[0] == 0]
        (vm,) = owners
        path = archive(fleet, fleet.peer, lane)
        fleet.control.succeed(staged(fleet.control, path, status=404, client=vm))
        fleet.peer.succeed(staged(fleet.peer, path, client=vm))
        assert fleet.invocation(vm) == fleet.actors[vm.name]
        fetched_by.add(vm.name)
    assert fetched_by == set(fleet.actors), fetched_by
    fleet.control.succeed('systemctl start nginx')


def strand_election_lock(fleet: Fleet, victim, survivor, charged):
    # Neither host timer is running. Hold the singleton that Election.acquire
    # must update, through the *restored* role and its own TLS writer proxy.
    # No changes to a ledger row or to the survivor's unit or socket timeout.
    hold = r"""BEGIN;
      SET LOCAL application_name='stranded-controller';
      SELECT epoch FROM hydra_resource_reserved.warm_fleet FOR UPDATE;
      \! sleep 120
      ROLLBACK;"""
    victim.succeed(
        f'printf %s {shlex.quote(hold)} >/run/hold.sql',
        'systemd-run --unit=stranded-controller --setenv=PATH=/run/current-system/sw/bin:/bin '
        f'--setenv=PGSERVICEFILE={DIRECTORY}/pg.conf '
        '$(command -v psql) -Xqw -v ON_ERROR_STOP=1 -d service=managed -f /run/hold.sql',
    )
    managed = local_db.replace('-d postgres', '-d managed') + ' -c '
    holder = (
        "SELECT pid FROM pg_stat_activity WHERE application_name='stranded-controller' "
        "AND usename='hydra_control' AND datname='managed' AND state='idle in transaction'"
    )
    backend = fleet.writer_node.wait_until_succeeds(
        managed + shlex.quote(holder) + ' | grep -Ex "[0-9]+"', timeout=timedelta(seconds=12)
    ).strip()
    assert backend.isdecimal(), backend
    epoch = managed + "'SELECT epoch FROM hydra_resource_reserved.warm_fleet'"
    before = int(fleet.writer_node.succeed(epoch))
    ip = fleet.infra.succeed(f"getent ahostsv4 {survivor.name} | head -1 | cut -d' ' -f1").strip()
    survivor.succeed('rm -f /run/host-pass.json', 'systemctl start --no-block hydra-host-group')
    waiting = (
        "SELECT a.pid FROM pg_stat_activity a JOIN pg_locks l USING(pid) "
        "WHERE a.datname='managed' AND a.usename='hydra_control' "
        f"AND a.client_addr='{ip}' AND {backend}=ANY(pg_blocking_pids(a.pid)) "
        "AND l.relation='hydra_resource_reserved.warm_fleet'::regclass "
        "AND l.mode='RowExclusiveLock' AND l.granted"
    )
    blocked = fleet.writer_node.wait_until_succeeds(
        managed + shlex.quote(waiting) + ' | grep -Ex "[0-9]+"', timeout=timedelta(seconds=12)
    ).strip()
    assert blocked.isdecimal(), blocked
    survivor.succeed('test ! -s /run/host-pass.json && test $(systemctl is-active hydra-host-group) = activating')
    assert sorted(fleet.launch_rows('s.held')) == charged
    start = time.monotonic()
    victim.crash()
    # Observe the original oneshot; never issue another start to rescue it.
    survivor.wait_until_succeeds('test $(systemctl is-active hydra-host-group) = inactive', timeout=timedelta(seconds=26))
    survivor.succeed('test $(systemctl show -p Result --value hydra-host-group) = success')
    report = json.loads(survivor.succeed('cat /run/host-pass.json'))
    assert report['elected'] is True and int(report['epoch']) == before + 1 == int(fleet.writer_node.succeed(epoch)), report
    assert not fleet.writer_node.succeed(managed + shlex.quote(f'SELECT pid FROM pg_stat_activity WHERE pid={backend}')).strip()
    for name, m in fleet.members(report).items():
        held(m, fleet.actors[name])
    assert sorted(fleet.launch_rows('s.held')) == charged
    print(
        f'Host election {before} -> {before + 1}: backend {blocked} blocked by {backend}, '
        f'one successful pass after controller crash in {time.monotonic() - start:.2f}s; original claims',
        flush=True,
    )


def lose_cache_acknowledgements(fleet: Fleet, charged):
    # Keep the original writer down for publication and settlement. Observe
    # the *successful* PUT at Garage, not merely a local file or a request.
    objects = {lane: fleet.outputs[lane].split('/')[-1].split('-')[0] + '.narinfo' for lane in fleet.lanes}
    for info in objects.values():
        fleet.infra.succeed(f'hydra-k3s-garage check-receiver-missing {info}', f'touch /run/cache-faults/{info}')
    fleet.infra.succeed(f'garage bucket allow {fleet.garage_bucket} --key publisher --write')
    metadata = {}
    observers = {}
    clients = set()
    for lane, info in objects.items():
        # Read directly at the backend, using the *receiver's* credentials.
        gate = '/run/cache-faults/' + info.removesuffix('.narinfo') + '.dropped'
        fleet.infra.wait_until_succeeds(f'test -s {gate}', timeout=timedelta(seconds=90))
        ip = fleet.infra.succeed(f'cat {gate}').strip()
        (vm,) = [vm for vm, _ in fleet.workers if vm.execute(f'test -e {fleet.outputs[lane]}')[0] == 0]
        assert ip == fleet.infra.succeed(f"getent ahostsv4 {vm.name} | head -1 | cut -d' ' -f1").strip()
        clients.add(ip)
        log = f"journalctl -u cache-relay -o cat | grep -F ' /{fleet.garage_bucket}/{info}'"
        fleet.infra.succeed(f"{log} | grep -F 'discarded 200 {ip} PUT '")
        fleet.infra.wait_until_succeeds(f"{log} | grep -F 'withheld retry {ip} '", timeout=timedelta(seconds=60))
        meta = fleet.infra.succeed(f'hydra-k3s-garage read-receiver {info}')
        assert f'StorePath: {fleet.outputs[lane]}' in meta.splitlines() and 'Sig: artifacts-1:' in meta, meta
        metadata[info] = meta
        observers[info] = (log, ip)
        assert fleet.invocation(vm) == fleet.actors[vm.name]
    assert len(clients) == 2 and sorted(fleet.launch_rows('true')) == charged
    for run in fleet.runs.values():
        state = run.read()
        assert state['status'] != 'succeeded' and not any(b['status'] == 'succeeded' for b in state['builds']), state
    for info in metadata:
        fleet.infra.succeed(f'rm /run/cache-faults/{info}')
    for info, (log, ip) in observers.items():
        path = f'/{fleet.garage_bucket}/{info}'
        fleet.machines.retry(lambda _: publication_retried(fleet.infra.succeed(log), ip, path), timeout=timedelta(seconds=75))
        assert not publication_retried(fleet.infra.succeed(log + " | grep -v '^forwarded 200 '"), ip, path)
    return metadata


def crash_writer(fleet: Fleet, while_building):
    if while_building:
        app_routes(fleet, fleet.writer_node)
    reports = retained_reports(fleet, fleet.writer_node)
    charged = sorted(fleet.launch_rows('true'))
    print('Original charges:', charged)
    assert len(charged) == 2 and {r[6] for r in charged} == set(fleet.actors.values()), charged
    assert all(r[2] == '0' and r[4:6] == ['t', 'claimed'] for r in charged), charged

    processes = {}

    def at_cut():
        for vm, _ in fleet.workers:
            if while_building:
                pid = vm.succeed(BUSY).strip()
                assert pid.isdecimal() and processes.setdefault(vm.name, pid) == pid, (vm.name, processes, pid)
            else:
                vm.fail(BUSY)
                vm.succeed(f"test -e {fleet.outputs['a']} || test -e {fleet.outputs['b']}")

    original = fail_over(fleet, fleet.active, at_cut)
    assert retained_reports(fleet, fleet.writer_node) == reports
    assert sorted(fleet.launch_rows('true')) == charged
    for host in fleet.controls if while_building else [fleet.active]:
        host.wait_until_succeeds('hydra-fleet-ready', timeout=timedelta(seconds=80))
    for vm, _ in fleet.workers:
        assert fleet.invocation(vm) == fleet.actors[vm.name]
    for name, m in fleet.inspect_group().items():
        held(m, fleet.actors[name])
        assert m['live'] == fleet.actors[name] and m['directoryRevision'] == 1, m
    if while_building:
        app_routes(fleet, fleet.writer_node)
        fleet.admin.succeed(OPERATOR_CMD + 'verify')
    return original, reports, charged


def rejoin_writer(fleet: Fleet, original, reports, charged):
    # Recovery must have finished with the original writer *offline*.
    assert retained_reports(fleet, fleet.writer_node) == reports
    # A successful GET can precede the worker's retirement, join evidence
    # and release. Observe both claims in one snapshot on the promoted node.
    stages = [
        ('t', 'claimed', ''),
        ('t', 'retired-claimed', ''),
        ('t', 'retired-claimed', 'whole-action-joined'),
        ('f', 'retired-claimed', 'whole-action-joined'),
    ]
    previous = [0] * len(charged)

    def joined(_):
        rows = sorted(fleet.launch_rows('true'))
        for i, (old, new) in enumerate(zip(charged, rows, strict=True)):
            assert old[:4] == new[:4] and old[6] == new[6], (old, new)
            state = (new[4], new[5], new[7])
            assert state in stages[previous[i] :], (previous[i], new)
            previous[i] = stages.index(state)
        print('Original claim retirement stages:', previous, flush=True)
        return all(stage == len(stages) - 1 for stage in previous)

    fleet.machines.retry(joined, timeout=timedelta(seconds=60))
    assert not fleet.launch_rows('s.held') and retained_reports(fleet, fleet.writer_node) == reports
    rejoin(fleet, original, fleet.active)
    assert retained_reports(fleet, original) == reports
    for run in fleet.runs.values():
        run.replay()


def evaluation_prefix(node, run_id, before):
    # A cursor can advance during promotion. Look up the same immutable row
    # by grant and ordinal, not the latest page or the current evaluator.
    sql = (
        "SELECT r.generation,r.operation,encode(r.report,'hex') "
        "FROM hydra_resource_reserved.report_rows r "
        "LEFT JOIN hydra_resource_reserved.report_successors s USING(request_id,generation) "
        f"WHERE r.request_id={run_id} AND r.ordinal=0 AND r.operation IS DISTINCT FROM s.successor"
    )
    cmd = local_db.replace('-d postgres', '-d ledger_a')
    (prefix,) = node.succeed(f'{cmd} -c {shlex.quote(sql)}').splitlines()
    (journal,) = initial_reports(node, 'a', patroni=True) - before['a']
    raw = journal.split('|')[-1]
    assert raw == prefix.split('|')[-1], (prefix, journal)
    assert json.loads(bytes.fromhex(raw))['attrPath'] == ['ci', 'a_prefix']
    return prefix, journal


def crash_during_evaluation(fleet: Fleet, run_id, before):
    # Cut the DB first, while the real Iets child is still evaluating and
    # the ledger has only the prefix. Then kill its host so the original
    # process cannot supply a missing report to the newly promoted writer.
    prefix = evaluation_prefix(fleet.writer_node, run_id, before)
    process = fleet.evaluator1.process
    assert process is not None and process.poll() is None
    pid = fleet.evaluator1.succeed('pgrep -u hydra-fleet -x iets').strip()
    assert pid.isdecimal(), pid

    def running():
        fleet.evaluator1.succeed(f'test "$(readlink /proc/{pid}/exe)" = {fleet.iets}')
        if fleet.writer_node.process is not None and fleet.writer_node.process.poll() is None:
            query = f"SELECT frontier, total IS NULL FROM hydra_resource_reserved.report_cursor WHERE request_id={run_id}"
            assert fleet.dba(f'psql -XqAtw -d ledger_a -c {shlex.quote(query)}').strip() == '1|t'

    original = fail_over(fleet, fleet.active, running, after_cut=fleet.evaluator1.crash)
    assert process.poll() is not None
    assert evaluation_prefix(fleet.writer_node, run_id, before) == prefix
    fleet.active.wait_until_succeeds('hydra-fleet-ready', timeout=timedelta(seconds=80))
    return original, prefix


def pause_original(fleet: Fleet, vm, run, before):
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
        vm.succeed(
            f'test "$(systemctl show -p FreezerState --value {unit})" = frozen',
            f'grep -Fx 0::$(systemctl show -p ControlGroup --value {unit}) /proc/{pid}/cgroup',
            f'test "$(readlink /proc/{pid}/exe)" = {fleet.iets}',
        )
        assert vm.succeed(identity).strip() == invocation_id

    frozen()
    prefix = evaluation_prefix(fleet.writer_node, run.run_id, before)

    def sql(db, query):
        return fleet.dba(f'psql -XqAtw -v ON_ERROR_STOP=1 -d {db} -c {shlex.quote(query)}')

    def visible():
        run.replay()
        state = run.read()
        [build] = state['builds']
        assert state['status'] == state['evaluation']['status'] == build['status'] == 'succeeded', state
        assert build['selection'] == SELECTION and build['derivationPath'] == fleet.drvs['resumed'], build
        assert build['reportedPath'] == run.output == fleet.outputs['resumed']
        issue = f'hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover.json {run.trigger_id}'
        receipt = json.loads(fleet.receiver.succeed(issue))
        assert receipt['status'] == 'skipped' and receipt['path'] == run.output
        return receipt

    def resume(settled):
        frozen()
        assert evaluation_prefix(fleet.writer_node, run.run_id, before) == prefix
        winners = sql('managed', _WINNERS)
        receipt = visible()
        vm.succeed(f'systemctl thaw {unit}')
        query = (
            'SELECT next_ordinal FROM hydra_evaluation_journal.attempts '
            f'WHERE invocation={run.run_id} AND number=0 AND outcome IS NOT NULL'
        )

        def sealed(_):
            assert vm.process is not None and vm.process.poll() is None, 'original evaluator VM exited after thaw'
            return sql('journal_a', query).strip() == '2'

        fleet.machines.retry(sealed, timeout=timedelta(seconds=150))
        assert vm.succeed(identity).strip() == invocation_id
        assert visible() == receipt
        exact_late_seal(
            settled, read_evidence(sql), run.lane, run.run_id, accepted=fleet.drvs['resumed'], conflict=fleet.drvs['interrupted']
        )
        assert sql('managed', _WINNERS) == winners
        print('H8: late conflicting Iets seal after cold recovery; exact child, holds, winning builds and receiver unchanged')

    return resume


def listener_probe(port):
    # Hold eight independent cleartext HTTP/2 connections via the local
    # frontend. Require a SETTINGS frame before inspecting HAProxy's live
    # outgoing sockets. A single transient TCP health check cannot qualify.
    script = rf'''
set -o pipefail
peers() {{
    ss -4Hntp state established '( dport = :20060 or dport = :20061 )' |
        awk '/"haproxy"/ {{print $3, $4}}'
}}
before=$(peers)
for _ in {{1..8}}; do
    exec {{fd}}<>/dev/tcp/127.0.0.1/{port}
    printf 'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n\000\000\000\004\000\000\000\000\000' >&$fd
    od -An -v -tu1 -N9 <&$fd | awk 'NF == 9 && $4 == 4 {{ok=1}} END {{exit !ok}}'
done
peers | awk -v before="$before" 'BEGIN {{n=split(before,lines,"\n"); for (i=1;i<=n;i++) old[lines[i]]=1}}
    !($0 in old) {{print $2}}'
'''
    return shlex.join(['timeout', '10', 'bash', '-euc', script])


def routed(peers, expected):
    # Only the eight new probe sockets may count. Repeat a noisy sample
    # rather than using a prior session or a solitary TCP health check.
    return (len(peers) == 8 and len(expected) == 2 and set(peers) == expected
            and all(peers.count(p) >= 2 for p in expected))


def check_routing(gateway, reconcilers, authorities):
    primary, successor = authorities
    assert primary and successor and primary != successor
    queues = gateway['remote']['managedWarmQueues']
    assert sorted(q['jobset'] for q in queues) == ['a', 'b']
    for queue in queues:
        lane = queue['jobset']
        entry = queue['remote']
        config = reconcilers[lane]
        assert queue['project'] == config['project'] == 'demo' and config['jobset'] == lane
        for source, route in ((entry, queue), (config, config)):
            rule = source['managedWarmQueue']['rule']
            assert (rule['profile'], rule['authority']) == ('lane-' + lane, primary)
            peer = route['managedSuccessor']
            assert (peer['host'], peer['port'], peer['authority']) == ('127.0.0.1', 20061, successor)
        for route in (entry['evaluator'], config):
            assert (route['host'], route['port']) == ('127.0.0.1', 20060)
        assert entry['evaluator']['authority'] == primary


def roster_routes(fleet: Fleet, authorities):
    assert len(fleet.controls) == 3 and len(fleet.floor) == 2 and len(fleet.workers) == 2
    assert len(fleet.listeners) == 4 and len({vm.name for vm in fleet.applications}) == 9
    ports = {'a': 20060, 'b': 20061}
    assert fleet.endpoints['evaluators'] == {k: dict(host='127.0.0.1', port=v) for k, v in ports.items()}
    pools = {lane: set() for lane in ports}
    for lane, vm in fleet.listeners:
        vm.succeed('hydra-fleet-ready',
                   f"systemctl show -p ExecStart --value hydra-evaluator | grep -F ' 0.0.0.0:{ports[lane]}'")
        ip = vm.succeed("ip -4 -o addr show dev eth1 scope global | awk '{print $4}' | cut -d/ -f1").strip()
        assert ip and not ip.startswith('127.') and len(ip.splitlines()) == 1
        pools[lane].add(f'{ip}:{ports[lane]}')
    for vm, _ in fleet.workers:
        assert fleet.invocation(vm) == fleet.actors[vm.name]
    for ctl in fleet.controls:
        ctl.succeed('hydra-fleet-ready', 'systemctl is-active hydra-service-pool', 'systemctl is-active haproxy',
                    "curl -fsS http://localhost:8082/api/v1/ready | jq -e .ready", 'test ! -e /etc/hydra-fleet/gate-interlock')
        for unit in ('hydra-planner', 'hydra-reconcile-a', 'hydra-reconcile-b', 'hydra-scheduler'):
            expected = 'exec' if ctl in fleet.floor else 'notify'
            assert ctl.succeed(f'systemctl show --value -p Type {unit}').strip() == expected
        def installed(name):
            return json.loads(ctl.succeed(f'cat {DIRECTORY}/{name}.json'))

        check_routing(installed('gateway'), {lane: installed('reconcile-' + lane) for lane in fleet.lanes}, authorities)
        for lane, port in ports.items():
            def connected(last):
                status, output = ctl.execute(listener_probe(port))
                if not status and routed(output.split(), pools[lane]):
                    return True
                if last:
                    raise AssertionError((ctl.name, lane, status, output, pools[lane]))
                return False

            fleet.machines.retry(connected, timeout=timedelta(seconds=45))
