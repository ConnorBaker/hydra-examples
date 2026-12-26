import json
import shlex
from datetime import timedelta

from runner import DemoRun
from settlement import ObservedGrant

from .evidence import InitialBuilds
from .promotion import archive
from .recovery import audit_balances
from .setup import BUSY, DIRECTORY, SCHEDULER, SOURCES, Fleet, held, serving, staged


# Peer-loss variant only. Delay an admitted worker before it can claim
# a build. No worker death or reopening through registration.
def delayed_dispatch(fleet: Fleet, builds: InitialBuilds):
    # Admission on a fixed (reserveWhileCold=false) fleet requires live
    # gRPC challenges. Keep the managers up, but withdraw the only staging
    # backend until a grant exists. No controller timer is active here.
    initial = fleet.inspect_group()
    fleet.active.succeed('systemctl stop nginx')
    for vm, _ in fleet.workers:
        assert serving(initial[vm.name], fleet.actors[vm.name]), initial
        vm.wait_until_succeeds(
            f"curl -sS -o /dev/null -w '%{{http_code}}' --max-time 5 {fleet.staging_url}/nix-cache-info | grep -x 503",
            timeout=timedelta(seconds=25),
        )
    for vm in fleet.evaluators.values():
        vm.succeed(f'cp {SOURCES}/delayed.nix {SOURCES}/a.nix')
    run = DemoRun(fleet.gateway, 'a', 'systemd-no-show', force=True)
    fleet.machines.retry(lambda _: bool(fleet.launch_rows('s.held')), timeout=timedelta(seconds=90))
    [grant] = fleet.launch_rows('s.held')
    # A clean scheduler exit can follow an unconfirmed gRPC command.
    # Its remote Nix subprocess may still be retrying the 503. Keep the
    # backend unavailable until BOTH ends have drained; SIGSTOP on the
    # manager alone does not pause its children.
    fleet.active.succeed('systemctl stop hydra-scheduler', 'test "$(systemctl show -p Result --value hydra-scheduler)" = success')
    stopped = {}
    for vm, _ in fleet.workers:
        assert fleet.invocation(vm) == fleet.actors[vm.name]
        pid = vm.succeed('systemctl show -p MainPID --value hydra-worker').strip()
        assert pid.isdecimal() and int(pid) > 1
        group = vm.succeed('systemctl show -p ControlGroup --value hydra-worker').strip()
        assert group == '/system.slice/hydra-worker.service', group
        procs = '/sys/fs/cgroup' + group + '/cgroup.procs'
        pending = vm.succeed(f'cat {procs}').split()
        assert pid in pending
        if pending != [pid]:
            print(
                'Remote preflight outlived scheduler exit:',
                vm.name,
                vm.succeed(f'ps -o pid=,ppid=,comm= -p "$(paste -sd, {procs})"'),
                flush=True,
            )
        alone = f'test "$(cat {procs})" = {pid}'
        vm.wait_until_succeeds(alone, timeout=timedelta(seconds=100))
        stopped[vm.name] = pid
        vm.succeed(f'kill -STOP {pid}', f"test ! -e {fleet.drvs['delayed']} && test ! -e {fleet.outputs['delayed']}")
        vm.wait_until_succeeds(f"grep -Eq '^State:[[:space:]]+T' /proc/{pid}/status", timeout=timedelta(seconds=10))
        vm.succeed(alone)
    assert fleet.launch_rows('s.held') == [grant]
    rid, gen, _, claimant = grant[:4]
    assert grant == [rid, '0', '0', claimant, 't', '', '', ''], grant
    [(late_vm, _)] = [(vm, who) for vm, who in fleet.workers if who == claimant]
    [(winner, fallback)] = [(vm, who) for vm, who in fleet.workers if who != claimant]
    where = f'g.request_id={int(rid)} AND g.generation={int(gen)}'
    cmd = f'{SCHEDULER} replan-unused-managed-warm-group {DIRECTORY}/lane-a-schedule.json {run.trigger_id}'
    refusal = 'grant is not a pending held assignment on the target claimant'
    assert refusal in fleet.active.fail(f'{cmd} {fallback} 2>&1')
    assert fleet.launch_rows(where) == [grant]
    reply = json.loads(fleet.active.succeed(f'{cmd} {claimant} {fallback} --require-replacement'))
    assert reply == dict(action='replanned', assignment=1, claimant=fallback, operation=str(builds.operations[fallback])), reply
    retired = [rid, gen, '0', claimant, 'f', 'retired-unused', '', '']
    pending = [rid, gen, '1', fallback, 't', '', '', '']
    assert fleet.launch_rows(where) == [retired, pending]
    assert refusal in fleet.active.fail(f'{cmd} {claimant} {fallback} --require-replacement 2>&1')
    stale = f'timeout 60 gate /tmp/{late_vm.name}.json late {rid} {gen} 0'
    fleet.active.succeed(stale)
    # On this pin gRPC serves execution; SQL upkeep revisits unsettled
    # launches, not new grants. Count completed Launch.unsettledM scans
    # on the managed DB, not BEGIN, a connection, or any other SQL. Both
    # worker managers are stopped at this point. Extension in postgres only.
    fleet.dba_sql('CREATE EXTENSION pg_stat_statements;')
    scans = """SELECT coalesce(sum(calls),0) FROM pg_stat_statements
               WHERE dbid=(SELECT oid FROM pg_database WHERE datname='managed') AND userid='hydra_worker'::regrole
                 AND query LIKE '%encode(l.occurrence,%'
                 AND query LIKE '%hydra_resource_reserved.launches AS l%'
                 AND query LIKE '%WHERE l.boundary = %'
                 AND query LIKE '%ORDER BY g.request_id, g.generation, g.assignment LIMIT %'"""

    def completed_scans():
        return int(fleet.dba('psql -XqAtw -v ON_ERROR_STOP=1 -c ' + shlex.quote(scans)).strip())

    before = completed_scans()
    assert before > 0
    fleet.dba('psql -XqAtw -d managed -v ON_ERROR_STOP=1 -c "SET ROLE hydra_worker; SELECT 1;"')
    assert completed_scans() == before
    payload = archive(fleet, fleet.active, 'delayed')
    fleet.active.succeed('systemctl start nginx')
    for vm, _ in fleet.workers:
        vm.wait_until_succeeds(f'curl -fsS {fleet.staging_url}/nix-cache-info', timeout=timedelta(seconds=30))
    late_vm.succeed(f'kill -CONT {stopped[late_vm.name]}')
    fleet.active.succeed('systemctl start hydra-scheduler')
    fleet.machines.retry(lambda _: completed_scans() >= before + 2, timeout=timedelta(seconds=30))
    returned = fleet.inspect_group()
    assert serving(returned[late_vm.name], fleet.actors[late_vm.name]), returned
    held(returned[winner.name], fleet.actors[winner.name])
    assert fleet.invocation(late_vm) == fleet.actors[late_vm.name]
    winner.succeed(f"grep -Eq '^State:[[:space:]]+T' /proc/{stopped[winner.name]}/status")
    run.replay()
    assert fleet.launch_rows(where) == [retired, pending]
    assert run.read()['status'] != 'succeeded'
    fleet.active.fail(staged(fleet.active, fleet.narinfo('delayed')))
    audit_balances(fleet, 'managed', unfinished=1, held=1)
    winner.succeed(f'kill -CONT {stopped[winner.name]}')
    winner.wait_until_succeeds(BUSY, timeout=timedelta(seconds=90))
    actor = fleet.actors[winner.name]
    assert fleet.invocation(winner) == actor
    assert fleet.launch_rows(where) == [retired, [rid, gen, '1', fallback, 't', 'claimed', actor, '']]
    fleet.active.succeed(staged(fleet.active, fleet.narinfo('delayed'), client=winner))
    fleet.active.succeed(staged(fleet.active, payload, client=winner))
    late_vm.fail(BUSY)
    assert run.wait(150) == fleet.outputs['delayed']
    run.replay()
    fleet.active.succeed(stale)
    # Check stores, actor and archive independently of the metadata GET.
    print(
        'Delayed staging:',
        fleet.active.succeed(staged(fleet.active, fleet.narinfo('delayed'))).strip(),
        fleet.active.succeed(staged(fleet.active, payload)).strip(),
        flush=True,
    )
    late_vm.succeed(f"test ! -e {fleet.outputs['delayed']}")
    assert fleet.invocation(late_vm) == fleet.actors[late_vm.name]
    assert fleet.launch_rows(where)[0] == retired and not fleet.launch_rows('s.held')
    late_vm.succeed(f"test ! -e {fleet.drvs['delayed']}")
    fleet.active.fail(staged(fleet.active, payload, client=late_vm))
    fleet.active.fail(staged(fleet.active, fleet.narinfo('delayed'), client=late_vm))
    winner.succeed(f"test $(cat {fleet.outputs['delayed']}) = delayed")
    builds.physical[run.run_id, 0] = ObservedGrant(int(rid), builds.operations[claimant], int(claimant), None)
    builds.physical[run.run_id, 1] = ObservedGrant(int(rid), builds.operations[fallback], int(fallback), actor)
    print('Unused systemd grant:', run.run_id, rid, claimant, fleet.actors[late_vm.name], 'returned before', fallback, actor)
    return run
