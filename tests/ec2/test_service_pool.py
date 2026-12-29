"""Offline: one short-lived process at a time. No systemd or cloud access."""
import json
import os
from pathlib import Path
import select
import sys
import tempfile
import unittest
from unittest.mock import Mock, MagicMock, patch

import service_pool as pool


FLOOR = ['hydra-pool-control1', 'hydra-pool-control2']


class ServicePool(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name)
        self.hint = self.run_dir / pool.HINT
        self.hint.parent.mkdir()
        self.capacity = pool.Capacity(FLOOR, self.hint)

    def quiet(self, start=0):
        for now in range(start, start + pool.COOLDOWN, pool.PERIOD):
            self.capacity.update((True, 0, 0, FLOOR), now)
            self.assertFalse(self.hint.exists())
        now = start + pool.COOLDOWN
        self.capacity.update((True, 0, 0, FLOOR), now)
        self.assertTrue(pool.standby(self.hint, now))
        return now

    def test_resume_on_demand_lost_or_duplicate_peer_or_non_writer(self):
        for primary, pending, held, seen in (
                (True, 1, 0, FLOOR), (True, 0, 1, FLOOR), (True, 0, 0, FLOOR[1:]),
                (True, 0, 0, FLOOR + FLOOR[:1]), (False, 0, 0, FLOOR)):
            now = self.quiet()
            self.capacity.update((primary, pending, held, seen), now + pool.PERIOD)
            self.assertFalse(self.hint.exists())

    def test_second_spare_stagger_and_no_new_park_under_load(self):
        previous = FLOOR + ['hydra-pool-control3']
        second = pool.Capacity(previous, self.run_dir / 'second')
        for t in range(0, 65, 5):
            second.update((True, 0, 0, previous[::-1]), t)
        second.update((True, 1, 0, previous), 65)
        self.assertTrue(pool.standby(second.path, 65))
        second.update((True, 1, 2, previous), 70)
        for t in range(75, 180, 5):
            second.update((True, 1, 0, previous), t)
        self.assertFalse(second.path.exists())
        for t in range(180, 245, 5):
            second.update((True, 0, 0, previous), t)
        self.assertTrue(pool.standby(second.path, 240))
        second.update((True, 0, 0, FLOOR), 245)  # first spare itself lost
        self.assertFalse(second.path.exists())

    def test_expiry_and_sampling_gap(self):
        now = self.quiet()
        self.assertFalse(pool.standby(self.hint, now - 1))
        self.assertFalse(pool.standby(self.hint, now + pool.MAX_AGE))
        self.hint.write_text('broken')
        self.assertFalse(pool.standby(self.hint, now))
        self.quiet(now + pool.MAX_AGE)

    def test_require_every_local_service(self):
        with patch.object(pool.subprocess, 'run') as run:
            run.return_value = Mock(returncode=0, stdout=b'active\ninactive\n')
            self.assertFalse(pool.healthy(['x', 'y']))
            self.assertEqual(run.call_args.args[0], ['systemctl', 'is-active', 'x', 'y'])
            run.return_value.stdout = b'active\nactive\n'
            self.assertTrue(pool.healthy(['x', 'y']))

    @staticmethod
    def report(pending=0, charged=0):
        return json.dumps(dict(status='ok', mode='inspect', pulse=5, epoch=1,
                               members=[dict(blockingReasons=[], readyForLaunch=True)],
                               demand=dict(pending=pending, charged=charged, selected=2, unreserved=0,
                                           pulse=5, singleStatementSnapshot=True, routes=[])))

    def test_only_timely_native_counts_can_suppress_work(self):
        cur = Mock()
        cur.fetchone.return_value = True, FLOOR
        with patch.object(pool.subprocess, 'check_output') as command, patch.object(pool.time, 'monotonic') as clock:
            clock.return_value = 2
            for pending, charged in [(1, 0), (3, 2), (0, 1)]:
                command.return_value = self.report(pending, charged)
                self.assertEqual(pool.sample(cur, FLOOR, 0), (True, pending, charged, FLOOR))
            self.assertEqual(command.call_args.args[0][1:], ['inspect-managed-host-group', '/run/hydra-fleet/host-group.json'])
            self.assertEqual(command.call_args.kwargs['timeout'], 3)
            clock.side_effect = [1, pool.PERIOD]
            with self.assertRaises(TimeoutError):
                pool.sample(cur, FLOOR, 0)
            clock.side_effect = None
            for invalid in ('{}', self.report(False), self.report().replace('"pulse": 5', '"pulse": 2, "pulse": 5')):
                command.return_value = invalid
                with self.assertRaises(ValueError):
                    pool.sample(cur, FLOOR, 0)

    def test_observer_disconnect_wakes_spare(self):
        # Run the observer loop with a fake service manager and libpq session.
        env = {'HYDRA_POOL_PREVIOUS': 'control1 control2', 'HYDRA_POOL_OBSERVED': 'x y'}
        pg = MagicMock()
        db = pg.connect.return_value
        cursor = db.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (True, FLOOR)
        clock = [0]

        def advance(period):
            self.assertEqual(self.hint.exists(), clock[0] == pool.COOLDOWN)
            if clock[0] > pool.COOLDOWN:
                raise StopIteration
            clock[0] += period
            if clock[0] > pool.COOLDOWN:
                cursor.execute.side_effect = OSError('must not log database details')

        with (patch.dict(sys.modules, psycopg2=pg), patch.dict(os.environ, env),
              patch.object(pool, 'healthy', return_value=True),
              patch.object(pool.subprocess, 'check_output', return_value=self.report()),
              patch.object(pool, 'Capacity', return_value=self.capacity),
              patch.object(pool.time, 'monotonic', side_effect=lambda: clock[0]),
              patch.object(pool.time, 'sleep', side_effect=advance), patch('builtins.print') as log,
              self.assertRaises(StopIteration)):
            pool.observe('control3')
        pg.connect.assert_called_once_with(service='managed', application_name='hydra-pool-control3',
                                           connect_timeout=3, target_session_attrs='read-write')
        db.set_session.assert_called_once_with(readonly=True, autocommit=True)
        cursor.execute.assert_called_with(pool.PEERS, (FLOOR,))
        db.close.assert_called_once()
        log.assert_called_once_with('Overflow observation unavailable:', 'OSError')

    def test_real_poller_finishes_and_restarts_for_replacement(self):
        # Synchronous signal receipt models TERM at a pass boundary. A FIFO
        # confirms a real child was running and completed before standby.
        events = self.run_dir / 'events'
        os.mkfifo(events)
        reader = os.open(events, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        command = [sys.executable, '-I', '-B', '-c', '''
import os, signal, sys
signal.alarm(5)
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
fd = os.open(sys.argv[1], os.O_WRONLY)
os.write(fd, b'busy')
signal.sigwait({signal.SIGTERM})
os.write(fd, b'finished')
''', str(events)]
        states = []
        poller = pool.Supervisor('hydra-reconcile-a', command, self.run_dir, states.append)
        self.addCleanup(poller.stop)

        def started(now):
            poller.step(now)
            self.assertTrue(select.select([reader], [], [], 3)[0])
            self.assertEqual(os.read(reader, 32), b'busy')
            poller.step(now + 1)
            self.assertEqual('READY=1' in states[-1], now == 0)
            self.assertIn('STATUS=Running', states[-1])

        started(0)
        first = poller.child
        now = self.quiet()
        poller.step(now)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(os.read(reader, 32), b'finished')
        self.assertIsNone(poller.child)
        self.assertEqual(states[-1], 'STATUS=Standby')
        self.capacity.update((True, 0, 0, FLOOR[:1]), now + 5)
        started(now + 5)
        self.assertIsNot(first, poller.child)
        poller.stop()
        self.assertEqual(os.read(reader, 32), b'finished')

    def test_failed_initial_command_never_reports_ready(self):
        report = Mock()
        unit = pool.Supervisor('hydra-reconcile-b', [sys.executable, '-I', '-c', 'raise SystemExit(7)'],
                               self.run_dir, report)
        self.quiet()
        unit.step(60)
        self.assertEqual(unit.child.wait(timeout=3), 7)
        with self.assertRaises(RuntimeError):
            unit.step(61)
        report.assert_not_called()

    def test_scheduler_drains_before_planner_and_wakes_after_it(self):
        planner = pool.Supervisor('hydra-planner', ['plan'], self.run_dir, Mock())
        scheduler = pool.Supervisor('hydra-scheduler', ['schedule'], self.run_dir, Mock())
        planner.available.parent.mkdir()
        scheduler.asleep.parent.mkdir()
        children = [Mock() for _ in range(4)]
        for proc in children:
            proc.poll.return_value = None
            proc.wait.return_value = 0
        with patch.object(pool.subprocess, 'Popen', side_effect=children):
            for t in range(3):
                scheduler.step(t)
                planner.step(t)
            self.assertIs(planner.child, children[0])
            self.assertIs(scheduler.child, children[1])
            scheduler.step(3)
            t = self.quiet()
            planner.step(t)
            children[0].terminate.assert_not_called()
            scheduler.step(t)
            children[1].wait.assert_called_once()
            self.assertTrue(scheduler.asleep.exists())
            # A racing wake between checks must cancel the planner's stop.
            with patch.object(Path, 'exists', side_effect=[True, False]):
                planner.step(t)
            children[0].terminate.assert_not_called()
            planner.step(t + 1)
            children[0].wait.assert_called_once()
            self.assertFalse(planner.available.exists())
            # Stalled observer: no new hint. Both resume in order.
            t += pool.MAX_AGE
            scheduler.step(t)
            self.assertIsNone(scheduler.child)
            planner.step(t)
            planner.step(t + 1)
            scheduler.step(t + 1)
            self.assertIs(planner.child, children[2])
            self.assertIs(scheduler.child, children[3])


if __name__ == '__main__':
    unittest.main()
