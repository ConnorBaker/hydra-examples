"""Small machine doubles for state which must survive changes of host or process."""

import json
import unittest
from collections import deque
from contextlib import nullcontext

from artifacts import RecoveryBook
from fixture import Inputs, Machines

from .capacity import Capacity
from .isolated import SingleLoss
from .promotion import fail_over
from .recovery import recover
from .setup import Fleet


class Process:
    exited = False

    def poll(self):
        return 0 if self.exited else None


class Guest:
    def __init__(self, name):
        self.name = name
        self.process = Process()
        self.exit_on_crash = True
        self.steps = deque()

    def expect(self, contains, reply=''):
        self.steps.append((contains, reply))
        return self

    def issue(self, command):
        # Unexpected calls are errors even in tests expecting AssertionError.
        expected, reply = self.steps.popleft()
        if expected not in command:
            raise RuntimeError((self.name, expected, command))
        return reply

    def succeed(self, *commands):
        reply = self.issue('\n'.join(commands))
        return reply if isinstance(reply, str) else json.dumps(reply)

    def wait_until_succeeds(self, command, *, timeout):
        return self.succeed(command)

    def wait_for_open_port(self, port, *, timeout):
        self.issue(f'port {port}')

    def fail(self, command):
        self.issue('fail ' + command)

    def execute(self, command):
        return self.issue(command), ''

    def crash(self):
        self.process.exited = self.exit_on_crash
        self.process = Process()  # never use this one's status as evidence for the old one

    def shutdown(self):
        self.issue('shutdown')
        self.process.exited = True


class DriverTests(unittest.TestCase):
    def fleet(self, *, patroni=False, boundaries=False, capacity=False, lose_peer=False):
        flags = dict(patroni=patroni, boundaries=boundaries, capacity=capacity, lose_peer=lose_peer)
        names = 'admin receiver infra control peer evaluator1 evaluator2 worker1 worker2'.split()
        if capacity:
            names += ['spare', 'standby', 'evaluator3', 'evaluator4']
        db = {f'db{i}': f'192.0.2.{i}' for i in range(1, 4)} if patroni else {}
        nodes = {name: Guest(name) for name in [*names, *db]}
        for guest in nodes.values():
            self.addCleanup(self.assertFalse, guest.steps, guest.name)
        machines = Machines(nodes=nodes, subtest=nullcontext, retry=self.fail)
        paths = dict(tls_ca='/ca.pem', iets='/iets', parallel_iets='/parallel')
        data = dict(
            endpoints={'workers': {'a': dict(host='worker1', port=1), 'b': dict(host='worker2', port=2)}},
            slots={'a': dict(claimant='19'), 'b': dict(claimant='20')},
            queue=dict(batchSize=3, maxReceiveCount=5),
            db_addresses=db,
            ssm_ids={},
            staging_url='url',
            staging_port=3,
            receiver_password='fixture',
            receiver_databases=[],
            evaluation_args=[],
            legacy_args=[],
            observer_grants='',
            audit_grants='',
            retirement_grants='',
            delivery_grants='',
            garage_bucket='bucket',
            garage_region='region',
            garage_port=4,
            rds_host='infra',
            bootstrap_sql='',
            admin_pw='admin',
            ctrl_pw='ctrl',
            work_pw='work',
            eval_a_pw='a',
            eval_b_pw='b',
        )
        return Fleet(Inputs(paths, flags, data), machines)

    def test_fault_needs_original_exit_and_every_other_guest(self):
        for case in ('not-dead', 'returned', 'second-loss', 'changed-peer', 'exact'):
            with self.subTest(case=case):
                fleet = self.fleet(patroni=True)
                host = fleet.db_nodes['db2']
                cut = SingleLoss(fleet, host)
                host.exit_on_crash = case != 'not-dead'
                host.crash()
                if case != 'returned':
                    host.process = None
                if case == 'second-loss':
                    fleet.peer.process.exited = True
                if case == 'changed-peer':
                    fleet.peer.crash()
                if case == 'exact':
                    cut.check()
                else:
                    with self.assertRaises(AssertionError):
                        cut.check()

    def test_exactly_one_outstanding_provider_start(self):
        fleet = self.fleet(capacity=True)
        drill = Capacity(fleet)
        drill.prior_actions = ['stop-instances worker1']
        for count in (0, 2, 1):
            fleet.admin.expect('cat /run/provider/power-actions',
                               '\n'.join(drill.prior_actions + ['start-instances worker1'] * count))
            if count == 1:
                fleet.admin.expect('request-accepted')
                drill.in_flight()
            else:
                with self.assertRaises(AssertionError):
                    drill.in_flight()

    def test_new_work_between_supervisor_exit_and_provider_boot(self):
        fleet = self.fleet(capacity=True)
        fleet.worker1.process = fleet.worker2.process = None
        trial = Capacity(fleet)
        trial.window = SingleLoss(fleet, fleet.admin)
        trial.binding = {'wireHistory': 'a' * 64}
        standby = trial.standby
        for lane, rid, replay in [('a', 3, False), ('a', 3, True), ('b', 1003, False)]:
            fleet.control.expect(f'/{lane}/trigger', dict(runId=rid, durable=True, accepted=True, replayed=replay))
            fleet.control.expect(f'/{lane}/runs', dict(project='demo', name=lane, runs=[dict(id=rid, epoch='9')]))
        from runner import DemoRun
        trial.before = DemoRun(trial.ingress, 'a', 'original', force=True)
        with self.assertRaises(AssertionError):
            trial.fresh_after_takeover()
        fleet.admin.crash()
        fleet.admin.process = None
        standby.expect('.pending == 2 and .desired == 2').expect('fail test -e /run/provider/power-actions')
        trial.fresh_after_takeover()
        self.assertEqual(trial.after.trigger_id, 'v2-' + 'a' * 64 + '-loss-b')
        fleet.worker2.process = Process()
        trial.window.check()
        fleet.evaluator1.crash()
        with self.assertRaises(AssertionError):
            trial.window.check()

    def test_topologies(self):
        for options in ({}, {'lose_peer': True}, {'patroni': True}, {'patroni': True, 'boundaries': True}, {'capacity': True}):
            with self.subTest(options):
                fleet = self.fleet(**options)
                expected = ['control', 'peer', 'evaluator1', 'evaluator2']
                if options.get('capacity'):
                    expected = ['control', 'peer', 'spare', 'evaluator1', 'evaluator2', 'evaluator3', 'evaluator4']
                self.assertEqual([vm.name for vm in fleet.applications], expected + ['worker1', 'worker2'])
                self.assertEqual(len(fleet.db_nodes), 3 if options.get('patroni') else 0)
                self.assertEqual(fleet.workers, [(fleet.worker1, '19'), (fleet.worker2, '20')])
                self.assertIs(fleet.active, fleet.control)
                self.assertIs(fleet.storage.infra, fleet.infra)

    def test_queued_run_follows_gateway_across_loss(self):
        fleet = self.fleet()
        receipt = dict(runId=1, durable=True, accepted=True, replayed=True)
        history = dict(project='demo', name='a', runs=[dict(id=1, epoch='8')])
        refused = [['invalid', 'ValueError', None], ['conflict', 'HTTPError', 409]]
        response = dict(batchItemFailures=[dict(itemIdentifier=r[0]) for r in refused])
        rejected = dict(response=response, outcomes=refused)
        accepted = ['delivery-1', 'receipt', receipt]
        first = ['delivery-1', 'receipt', receipt | dict(replayed=False)]
        fleet.control.expect('/runs', dict(runs=[])).expect('deliver ', dict(response=response, outcomes=[*refused, first]))
        fleet.control.expect('/trigger', receipt).expect('/runs', history)
        run, redrive = fleet.queued_trigger()
        with self.assertRaises(AssertionError):
            redrive()  # still on the sender
        fleet.active = fleet.peer
        fleet.peer.expect('deliver ', dict(response=response, outcomes=[*refused, accepted]))
        for _ in range(4):
            fleet.peer.expect('deliver ', rejected)
        fleet.peer.expect('corrected', dict(response=dict(batchItemFailures=[]), outcomes=[['corrected', 'receipt', receipt]]))
        fleet.peer.expect('/trigger', receipt).expect('/runs', history)
        redrive()
        # A queued request must not overwrite the worker registration helper.
        actor = 'a' * 32
        cfg = dict(claimant='19', pool='pool', history='history')
        fleet.configs = {'worker1': cfg}
        fleet.peer.expect(
            f'19 {actor} --once',
            dict(
                **cfg,
                status='registered',
                elected=True,
                admitted=actor,
                reopened=True,
                directoryUpdated=True,
                directoryRevision=2,
            ),
        )
        fleet.registered(fleet.peer, fleet.worker1, actor, advertise=True)
        fleet.peer.expect('/trigger', receipt | dict(runId=2))
        with self.assertRaisesRegex(AssertionError, 'changed run identity'):
            run.replay()

    def test_promotion_requires_exit_of_the_original_process(self):
        for exited in (False, True):
            with self.subTest(exited=exited):
                fleet = self.fleet(patroni=True)
                old, candidate, sync = fleet.db_nodes.values()
                old.exit_on_crash = exited
                fleet.writer_node = old
                fleet.peer.expect('/primary', 'db1')
                old.expect('hydra-patroni-ready', 'db2')
                candidate.expect('--standby db2').expect('pg_is_in_recovery').expect('pg_last_wal_replay_lsn')
                if not exited:
                    with self.assertRaises(AssertionError):
                        fail_over(fleet, fleet.peer, lambda: None)
                    self.assertIs(fleet.writer_node, old)
                    continue
                fleet.peer.expect('/primary', 'db2')
                candidate.expect('pg_last_wal_replay_lsn').expect('hydra-patroni-ready', 'db3')
                sync.expect('--standby db3').expect('pg_is_in_recovery')
                candidate.expect('PGHOST=/var/lib/patroni', 'new writer')
                read = fleet.read_release_rows
                self.assertIs(fail_over(fleet, fleet.peer, lambda: None), old)
                self.assertIs(fleet.writer_node, candidate)
                self.assertEqual(read('managed', 'SELECT 1'), 'new writer')

    def test_cold_import_and_exact_skip(self):
        path = '/nix/store/' + '0' * 32 + '-out'
        handle = dict(directory='/tmp/recover-test', destination='probe-receiver', identity='a' * 64, key='key')
        receipt = dict(
            status='confirmed',
            path=path,
            reference=json.dumps(handle),
            narSize=42,
            narHash='sha256-' + 'a' * 43 + '=',
            closureSha256='b' * 64,
        )
        for case in ('warm', 'changed', 'exact'):
            with self.subTest(case=case):
                fleet = self.fleet()
                fleet.receipts = {'a': {}}
                fleet.jobs = {'test': 'a'}
                fleet.outputs = {'a': path}
                fleet.cache_pub = 'fixture'
                fleet.recoveries = RecoveryBook('history', 'probe-receiver')
                fleet.control.expect('args.json').expect('render recoveryConfig', {})
                fleet.receiver.expect('recover.json').expect('test ! -e ' + path, int(case == 'warm'))
                if case != 'warm':
                    again = receipt | dict(status='skipped', narSize=41 if case == 'changed' else 42)
                    fleet.receiver.expect('test ! -e /run/hydra-fleet/signing').expect('--recover-published', receipt)
                    fleet.receiver.expect('cat ' + path).expect('test ! -e ' + path, 1).expect('--recover-published', again)
                if case == 'exact':
                    self.assertEqual(recover(fleet, 'a', 'test'), path)
                    self.assertEqual(list(fleet.recoveries.confirmations), [('a', 'test')])
                else:
                    with self.assertRaises(AssertionError):
                        recover(fleet, 'a', 'test')
                    self.assertFalse(fleet.recoveries.confirmations)

    def test_scale_down_checks_the_retained_invocation_before_shutdown(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                fleet = self.fleet(capacity=True)
                actor = 'a' * 32
                fleet.configs = {vm.name: dict(claimant=claimant) for vm, claimant in fleet.workers}
                fleet.worker1.expect('port 1').expect('InvocationID', actor).expect('fail systemctl is-active hydra-worker')
                fleet.admin.expect('scale', dict(worker='worker1', phase='stopping'))
                rows = [dict(host=name, **config) for name, config in fleet.configs.items()]
                rows[0].update(held=False, admitted=None, directoryWorker='b' * 32 if stale else actor)
                fleet.control.expect('inspect-managed-host-group', dict(members=rows))
                if stale:
                    with self.assertRaises(AssertionError):
                        Capacity(fleet).down(fleet.worker1)
                    self.assertFalse(fleet.worker1.process.exited)
                else:
                    fleet.admin.expect('scale', dict(observed='running')).expect('touch /run/worker1.stopped')
                    fleet.admin.expect('scale', dict(worker='worker1', phase='stopped'))
                    fleet.worker1.expect('shutdown')
                    Capacity(fleet).down(fleet.worker1)
                    self.assertTrue(fleet.worker1.process.exited)
