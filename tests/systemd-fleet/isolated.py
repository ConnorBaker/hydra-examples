"""One permanent guest loss per fresh installation, never a restart as proof."""

import shlex
from datetime import timedelta
from functools import partial

from rescue import compare_reports, initial_reports, one_rescue_record, rescue_source, settled_fleet
from runner import DemoRun
from settlement import ObservedGrant

from .evidence import Admissions, Prepared
from .promotion import app_routes, fail_over, registrations, roster_routes
from .recovery import audit_balances, grant_receiver, recover, start_receiver
from .retirement import evaluator_identity, retire_original
from .setup import BUSY, OPERATOR_CMD, SOURCES, Fleet, staged
from .worker_loss import lose_worker


class SingleLoss:
    """Keep the original QEMU handles, including every *other* running role."""

    def __init__(self, fleet: Fleet, victim):
        # The cold receiver hasn't booted. In the supervisor trial both
        # persistent slots intentionally start stopped and cycle under test.
        excluded = [fleet.receiver]
        if fleet.capacity:
            excluded.extend(fleet.hosts.values())
        self.victim = victim
        self.peers = []
        for vm in fleet.machines.nodes.values():
            if vm not in excluded:
                proc = vm.process
                assert proc is not None and proc.poll() is None, vm.name
                if vm is not victim:
                    self.peers.append((vm, proc))
        assert victim in fleet.machines.nodes.values() and victim not in excluded
        self.original = victim.process

    def check(self):
        assert self.original.poll() is not None, self.victim.name
        assert self.victim.process is None or self.victim.process is self.original, self.victim.name
        for vm, proc in self.peers:
            assert vm.process is proc and proc.poll() is None, vm.name


def lose_writer(fleet: Fleet):
    for vm in fleet.controls:
        vm.succeed('systemctl stop hydra-reconcile-a hydra-reconcile-b')
    first = DemoRun(fleet.gateway, 'a', 'probe-a', force=True)
    old = fleet.writer_node
    registered = registrations(old, 'a')
    assert len(registered) == 1 and not registrations(old, 'b')

    def paused():
        for vm in fleet.controls:
            for unit in ('hydra-reconcile-a', 'hydra-reconcile-b', 'hydra-scheduler'):
                assert vm.succeed(f'systemctl show -p ActiveState --value {unit}').strip() == 'inactive'

    victim = fail_over(fleet, fleet.peer, paused, acknowledged=True)
    assert victim is old
    app_routes(fleet, fleet.writer_node)
    assert registrations(fleet.writer_node, 'a') == registered
    assert not initial_reports(fleet.writer_node, 'a', patroni=True)
    first.replay()
    assert registrations(fleet.writer_node, 'a') == registered
    return first


def lose_producer(fleet: Fleet):
    before = {lane: initial_reports(fleet.writer_node, lane) for lane in fleet.lanes}
    for vm in fleet.evaluators.values():
        source = rescue_source(f'{SOURCES}/resumed.nix')
        vm.succeed(f'printf %s {shlex.quote(source)} > {SOURCES}/a.nix')
    origin = fleet.evaluator1
    origin.succeed('touch /tmp/slow-eval-a')
    first = DemoRun(fleet.gateway, 'a', 'systemd-eval-loss', force=True)

    fleet.machines.retry(lambda _: one_rescue_record(fleet.read_release_rows, first, successor=False),
                         timeout=timedelta(seconds=60))
    original = evaluator_identity(fleet, origin, first)
    origin.crash()
    fleet.machines.retry(lambda _: one_rescue_record(fleet.read_release_rows, first, successor=True),
                         timeout=timedelta(seconds=90))
    # Do this before fresh B adds another attempt to the same journal.
    fleet.machines.retry(lambda last: compare_reports(fleet.writer_node, before, last), timeout=timedelta(seconds=60))
    return first, original


def promote_during_build(fleet: Fleet, run, worker, grant):
    # Unlike the paired registration cut, cross promotion with a live Nix
    # process. Block publication until the promoted writer proves the hold.
    assert run.lane == 'a'
    old = fleet.writer_node
    app_routes(fleet, old)
    registered = registrations(old, 'a')
    reports = initial_reports(old, 'a', patroni=True)
    assert len(registered) == 1 and registered[0].startswith(f'{run.run_id}|') and not registrations(old, 'b')
    [report] = reports
    assert report.startswith(f'{run.run_id}|0|')
    assert not initial_reports(old, 'b', patroni=True)
    fleet.infra.succeed(f'garage bucket deny {fleet.garage_bucket} --key publisher --write')
    pid = worker.succeed(BUSY).strip()
    assert pid.isdecimal()

    def running():
        assert worker.succeed(BUSY).strip() == pid

    victim = fail_over(fleet, fleet.peer, running)
    assert victim is old
    # A denied publication can retain the grant after the process exits.
    # The very same build must still be alive once the new writer is ready.
    running()
    promoted = fleet.writer_node
    app_routes(fleet, promoted)
    assert registrations(promoted, 'a') == registered
    assert initial_reports(promoted, 'a', patroni=True) == reports
    assert not initial_reports(promoted, 'b', patroni=True)
    assert fleet.launch_rows('s.held') == [grant]
    for ctl in fleet.controls:
        ctl.wait_until_succeeds('hydra-fleet-ready', timeout=timedelta(seconds=80))
    run.replay()
    assert fleet.invocation(worker) == grant[6] and fleet.launch_rows('s.held') == [grant]
    fleet.infra.succeed(f'garage bucket allow {fleet.garage_bucket} --key publisher --write')


def claimed(fleet: Fleet, run, operations, physical, *, workers, fault=None):
    # No competing work. Observe a real build, then bind request, actor and
    # claimant to that machine before cutting the controller or writer.
    def busy(_):
        return any(vm.execute(BUSY)[0] == 0 for vm, _ in workers)

    fleet.machines.retry(busy, timeout=timedelta(seconds=150))
    [(worker, claimant)] = [(vm, slot) for vm, slot in workers if vm.execute(BUSY)[0] == 0]
    actor = fleet.actors[worker.name]
    assert fleet.invocation(worker) == actor
    [row] = fleet.launch_rows('s.held')
    assert row[1:] == ['0', '0', claimant, 't', 'claimed', actor, ''], row
    physical[run.run_id, 0] = ObservedGrant(int(row[0]), operations[claimant], int(claimant), actor)
    worker.succeed(BUSY)
    if fault == 'writer':
        promote_during_build(fleet, run, worker, row)
    elif fault == 'controller':
        fleet.primary.crash()
        fleet.active = fleet.backup
        run.replay()
    job = fleet.jobs[run.trigger_id]
    assert run.wait(180) == fleet.outputs[job]
    worker.succeed(f'test "$(cat {fleet.outputs[job]})" = {job}')
    return worker


def replay_controllers(fleet: Fleet, requests):
    original = fleet.active
    try:
        for controller in fleet.controls:
            fleet.active = controller
            for request in requests:
                request.replay()
                assert request.wait(30) == fleet.outputs[fleet.jobs[request.trigger_id]]
    finally:
        fleet.active = original


def run(fleet: Fleet, prepared: Prepared, admissions: Admissions, *, shared_writer=False):
    if shared_writer:
        assert fleet.db_nodes and fleet.failure is None
        assert prepared.saved.get('evaluationRouting') == 'shared-v1', 'expected shared installation before writer loss'
    failure = 'writer' if shared_writer else fleet.failure
    assert failure is not None
    victim = {'controller': fleet.primary, 'writer': fleet.writer_node,
              'producer': fleet.evaluator1, 'worker': fleet.worker1}[failure]
    window = SingleLoss(fleet, victim)
    operations = {s['claimant']: int(s['operation']) for s in fleet.slots.values()}
    physical = {}
    workers = fleet.workers
    rescued = reassigned = original = None
    with fleet.machines.subtest(f'Lose only {failure} after accepting the first handle'):
        if failure == 'writer' and not shared_writer:
            first = lose_writer(fleet)
        for ctl in fleet.controls:
            ctl.succeed('systemctl start hydra-reconcile-a hydra-reconcile-b hydra-scheduler')
        if fleet.full_roster:
            assert shared_writer
            with fleet.machines.subtest('Route both journal pools through all three controllers before writer loss'):
                roster_routes(fleet, prepared.saved['authorities'])
        if failure == 'worker':
            # Original B on worker1, assignment 1 on worker2. Never reopen
            # or replace the dead worker. The second request uses fresh A.
            cut = lose_worker(fleet, admissions, operations, physical)
            assert cut.victim is victim and cut.process is window.original
            first = cut.run
            reassigned = first.run_id
            workers = [(cut.fallback, cut.claimant)]
        else:
            fault = None
            if failure == 'producer':
                first, original = lose_producer(fleet)
                rescued = first.run_id
            elif failure == 'controller' or shared_writer:
                first = DemoRun(fleet.gateway, 'a', 'probe-a', force=True)
                fault = failure
            claimed(fleet, first, operations, physical, workers=workers, fault=fault)
        window.check()
        if original:
            retire_original(fleet, fleet.active, first, original, delayed=False)
        assert not fleet.launch_rows('s.held')
        first.replay()
        assert first.wait(30) == fleet.outputs[fleet.jobs[first.trigger_id]]

    with fleet.machines.subtest(f'New request and independent recovery while {failure} remains absent'):
        lane = 'a' if first.lane == 'b' else 'b'
        for vm, _ in workers:
            vm.succeed(f'test ! -e {fleet.drvs[lane]}', f'test ! -e {fleet.outputs[lane]}')
        window.check()
        second = DemoRun(fleet.gateway, lane, 'probe-' + lane, force=True)
        assert {item.lane: item.run_id for item in (first, second)} == {'a': 1, 'b': 1001}
        winner = claimed(fleet, second, operations, physical, workers=workers)
        if failure == 'controller':
            fleet.backup.succeed(staged(fleet.backup, fleet.narinfo(lane), client=winner))
        window.check()
        fleet.admin.succeed(OPERATOR_CMD + f'checkpoint --controller {fleet.active.name}')
        audit_balances(fleet)
        requests = [first, second]

        def snapshot(*, pending=()):
            return settled_fleet(fleet.writer_node, requests, rescued, recoveries=fleet.recoveries,
                                 patroni=bool(fleet.db_nodes), reassigned=reassigned, physical=physical,
                                 before_recovery=pending, shared_record=prepared.saved if shared_writer else None)

        settled = snapshot(pending=[item.run_id for item in requests])
        grant_receiver(fleet)
        start_receiver(fleet, prepared.recv_creds)
        if fleet.full_roster:
            replay_controllers(fleet, requests)
        for item in requests:
            window.check()
            if not fleet.full_roster:
                item.replay()
                assert item.wait(30) == fleet.outputs[fleet.jobs[item.trigger_id]]
            item.recover(partial(recover, fleet))
        assert settled == snapshot()
        audit_balances(fleet)
        window.check()

    if fleet.full_roster:
        with fleet.machines.subtest('Verify nine application roles and both journal pools on the promoted writer'):
            app_routes(fleet, fleet.writer_node)
            roster_routes(fleet, prepared.saved['authorities'])
            window.check()
    if shared_writer:
        mode = ' (full roster)' if fleet.full_roster else ''
        print(f'Shared Patroni{mode}: writer promoted during build; both lanes on journal_a, '
              'exact replay and cold signed recovery', flush=True)
    elif failure == 'writer':
        assert 'evaluationRouting' not in prepared.saved
        print('Paired Patroni: registration survived promotion; replay and cold signed recovery', flush=True)
