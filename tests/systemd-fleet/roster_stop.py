import re
import shlex
import time
from datetime import timedelta

from rescue import settled_fleet

from .evidence import Settlement
from .recovery import audit_balances
from .setup import DIRECTORY, Fleet


# Run only after the ordinary six-role restore, with both workers inactive.
# Unlike the earlier scheduler probe, both clients are real restored pollers.
def stop_restored_pollers(fleet: Fleet):
    unit = 'hydra-reconcile-b'
    relation = 'hydra_resource_reserved.trigger_cursor'
    deadline = timedelta(seconds=30)

    def ledger(query):
        return fleet.dba('psql -XqAtw -v ON_ERROR_STOP=1 -d ledger_b -c ' + shlex.quote(query)).strip()

    def revision():
        return int(ledger(f'SELECT revision FROM {relation}'))

    def invocation_id(vm):
        ident = vm.succeed(f'systemctl show -p InvocationID --value {unit}').strip()
        assert re.fullmatch('[0-9a-f]{32}', ident)
        return ident

    # A name can resolve to both IPv4 and IPv6. Observe the source actually
    # used by a verified connection from each guest, not a guessed A record.
    ips = {}
    ipv4 = {}
    for vm in fleet.controls:
        vm.succeed(f'test "$(systemctl show -p KillMode --value {unit})" = mixed', f'systemctl stop {unit}')
        ipv4[vm.name] = fleet.infra.succeed(f"getent ahostsv4 {vm.name} | head -1 | cut -d' ' -f1").strip()
        client = vm.succeed(
            f'PGSERVICEFILE={DIRECTORY}/pg.conf psql -XqAtw -v ON_ERROR_STOP=1 -d service=ledger_b '
            '-c "SELECT host(inet_client_addr()) FROM pg_stat_ssl WHERE pid=pg_backend_pid() AND ssl"'
        )
        ips[vm.name] = client.strip()
    assert all(ips.values()) and len(set(ips.values())) == 2
    print(f'H5 restored B: TLS sources {ips}, IPv4-only lookup {ipv4}', flush=True)
    before = revision()
    assert before > 0
    # SHARE lets both clients verify and read the restored cursor before they
    # block on the *write*. ACCESS EXCLUSIVE could block startup verification,
    # before the poller has even installed its signal handlers.
    hold = rf"""BEGIN;
      SET LOCAL application_name='roster-barrier';
      LOCK TABLE {relation} IN SHARE MODE;
      \! timeout 120 sh -c 'until test -e /run/release-roster; do sleep 0.1; done'
      ROLLBACK;"""
    fleet.peer.succeed(
        f'printf %s {shlex.quote(hold)} >/run/block-roster.sql',
        'systemd-run --unit=roster-barrier --setenv=PATH=/run/current-system/sw/bin:/bin '
        f'--setenv=PGSERVICEFILE={DIRECTORY}/pg.conf '
        '$(command -v psql) -Xqw -v ON_ERROR_STOP=1 -d service=ledger_b -f /run/block-roster.sql',
    )
    holder = (
        "SELECT pid FROM pg_stat_activity WHERE application_name='roster-barrier' "
        "AND datname='ledger_b' AND state='idle in transaction'"
    )
    fleet.machines.retry(lambda _: ledger(holder).isdecimal(), timeout=deadline)
    owner = int(ledger(holder))

    def blocked():
        rows = ledger(f"""SELECT host(a.client_addr),a.pid FROM pg_stat_activity a
          JOIN pg_stat_ssl s USING(pid) JOIN pg_locks l USING(pid)
          WHERE a.datname='ledger_b' AND a.usename='hydra_control' AND s.ssl
            AND a.state='active' AND {owner}=ANY(pg_blocking_pids(a.pid))
            AND l.relation='{relation}'::regclass AND NOT l.granted AND l.mode='RowExclusiveLock'""")
        waiting = dict(row.split('|') for row in rows.splitlines())
        assert len(waiting) == len(rows.splitlines()), rows
        return waiting

    ids = {}
    try:
        for vm in fleet.controls:
            vm.succeed(f'systemctl start {unit}')
            ids[vm.name] = invocation_id(vm)

        def paired(last):
            seen = blocked()
            if last:
                print(f'H5 restored B: expected TLS sources {ips}, saw cursor waiters {seen}', flush=True)
            return set(seen) == set(ips.values())

        fleet.machines.retry(paired, timeout=deadline)
        waiters = blocked()
        assert set(waiters) == set(ips.values()) and len(set(waiters.values())) == 2
        assert revision() == before
        print(f'H5 restored B: owner={owner} writers={waiters} IPv4 match={set(waiters) == set(ipv4.values())}', flush=True)
        fleet.control.block()
        try:
            started = time.monotonic()
            for vm in fleet.controls:
                vm.succeed(f'systemctl stop --no-block {unit}')
                vm.wait_until_succeeds(
                    f'test "$(systemctl show -p SubState --value {unit})" = stop-sigterm', timeout=timedelta(seconds=5)
                )
            assert blocked() == waiters
            fleet.control.wait_until_succeeds(f'test "$(systemctl is-active {unit})" = inactive', timeout=timedelta(seconds=65))
            elapsed = time.monotonic() - started
            fleet.peer.succeed(f'test "$(systemctl show -p SubState --value {unit})" = stop-sigterm')
            remaining = blocked()
            assert remaining[ips['peer']] == waiters[ips['peer']] and revision() == before
        finally:
            fleet.control.unblock()
    finally:
        fleet.peer.succeed('touch /run/release-roster')
    fleet.peer.wait_until_succeeds(f'test "$(systemctl is-active {unit})" = inactive', timeout=deadline)
    traces = {}
    for vm in fleet.controls:
        ident = ids[vm.name]
        vm.succeed(f'test "$(systemctl show -p Result --value {unit})" = success')
        exits = vm.succeed(f'cat /var/lib/hydra-stop-probes/{unit}').splitlines()
        assert exits.count(ident + ' success present') == 1
        traces[vm.name] = vm.succeed(f'journalctl _SYSTEMD_INVOCATION_ID={ident} -o cat --no-pager')
    assert traces['control'].count('roster visit: PostgreSQL query failed') == 1, traces
    assert 'transferred' not in traces['control'] and 'status 143' not in traces['control'], traces
    assert 'roster visit:' not in traces['peer'] and traces['peer'].splitlines().count('transferred') == 1, traces
    (outcome,) = re.findall(r'^invocation (100[12]) (advanced|superseded)$', traces['peer'], re.MULTILINE)
    # The disconnected backend might still commit after its client exits.
    # Either reply on the connected side must agree with exactly one advance.
    pids = ','.join([str(owner), *waiters.values()])
    fleet.machines.retry(lambda _: not ledger(f'SELECT pid FROM pg_stat_activity WHERE pid IN ({pids})'), timeout=deadline)
    assert revision() == before + 1
    print(
        f'H5 restored B: {elapsed:.2f}s to inactive with failed pass, blocked at client exit={len(remaining)}, '
        f'peer {outcome}, revision {before} -> {before + 1}'
    )
    for vm in fleet.controls:
        initial = revision()
        vm.succeed(f'systemctl start {unit}')
        assert invocation_id(vm) != ids[vm.name]
        fleet.machines.retry(lambda _: revision() > initial, timeout=deadline)
        vm.succeed(f'systemctl stop {unit}')
        print(f'H5 restored B: {vm.name} alone after restart, revision {initial} -> {revision()}')
    for vm in fleet.controls:
        vm.succeed(f'systemctl start {unit}', 'hydra-fleet-ready')


def check_reconcilers(fleet: Fleet, settlement: Settlement):
    with fleet.machines.subtest('Stop two restored reconcilers during the same cursor write with only one client disconnected'):
        stop_restored_pollers(fleet)
        audit_balances(fleet)
        for run in settlement.finished:
            run.replay()
        assert (
            settled_fleet(
                fleet.infra,
                settlement.finished,
                settlement.loss.run_id,
                recoveries=fleet.recoveries,
                reassigned=settlement.lost.run_id,
                physical=settlement.physical,
            )
            == settlement.snapshot
        )
