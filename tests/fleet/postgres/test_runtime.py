"""Local controls for the PostgreSQL fixture. No databases, listeners or credentials."""

import json
import signal
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from fixture import Inputs

from .checkpoint import check_visits
from .fake_kubectl import main as kubectl
from .fleet import gateway_request
from .provision import prepare_sources
from .runtime import Lab


class Runtime(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / 'two lanes'

    def open(self, cleanup, *, parallel=None, **flags):
        defaults = dict(load=False, expansion=False, historical_reads=False,
                        outage=False, entry=False, fallback=False, shutdown=False, charged_stop=False,
                        accounting=False, shared=False,
                        listener_drain=False, gateway_lookup=False)
        data = dict(migration='installed', parallel_journal=parallel, checkpoint=None,
                    reverse=None, budget=None, additions=[])
        return Lab.open(Inputs(paths={}, flags=defaults | flags, data=data), cleanup, self.work, '/unused')

    def test_sources(self):
        for parallel in (None, 'match', 'mismatch', 'conflict', 'unmatched'):
            with self.subTest(parallel=parallel), ExitStack() as cleanup:
                lab = self.open(cleanup, parallel=parallel)
                sources = prepare_sources(lab)
                self.assertEqual(list(sources), ['a', 'b'])
                for lane, spec in sources.items():
                    self.assertEqual(Path(spec['source']).read_text(), f'placeholder-{lane}\n')
                    self.assertTrue((self.work / f'{lane}.nix.release').exists())
                    if parallel is not None:
                        self.assertEqual(spec['evaluationArgs'], ['--impure', '--workers', '2', '--force-recurse',
                                                                  '--no-instantiate', '--deterministic-reports'])
                    else:
                        self.assertNotIn('evaluationArgs', spec)

    def test_gateway_status(self):
        base = '/api/v1/jobsets/demo/a'
        intent = dict(triggerId='lost', force=False)
        with patch(f'{gateway_request.__module__}.urlopen') as open_url:
            response = open_url.return_value.__enter__.return_value
            response.read.return_value = b'{"runId":1}'
            for suffix, payload, status in [('/trigger', intent, 202), ('/trigger/lookup', intent, 200),
                                            ('/runs/21/1', None, 200)]:
                with self.subTest(suffix=suffix):
                    response.status = status
                    self.assertEqual(gateway_request(80, base + suffix, payload), {'runId': 1})
                    response.status = 200 if status == 202 else 202
                    with self.assertRaises(AssertionError):
                        gateway_request(80, base + suffix, payload)
            response.status = 200
            response.read.return_value = b'{"runId":2,"runId":1}'
            with self.assertRaisesRegex(AssertionError, 'duplicate JSON field'):
                gateway_request(80, base + '/trigger/lookup', intent)

    def test_checkpoint_poll_requires_child_proof(self):
        winner = (0, 'invocation 1 advanced\ntransferred\n', '')
        reason = 'changed pending selection'

        def check(detail, *, unavailable=False):
            error = f'hydra-evaluation-reconciler-postgres: roster visit: {detail}: {reason}\n'
            peer = (0, 'invocation 1 superseded\n', error)
            return check_visits([winner, peer], True, reason, 7, unavailable)

        confirmed = 'optimistic checkpoint contention (superseded; peer committed verified child 7:0)'
        refused = 'visit failed (superseded)'
        self.assertEqual(check(confirmed)[1], ('superseded', 'verified'))
        self.assertEqual(check(refused, unavailable=True)[1], ('superseded', 'unclassified'))
        with self.assertRaises(AssertionError):
            check(refused)
        with self.assertRaises(AssertionError):
            check(confirmed.replace('7:0', '8:0'))
        with self.assertRaises(AssertionError):
            check(confirmed, unavailable=True)

    def test_failed_start_stops_prior_child(self):
        # Hold stdin open until after the failed second launch. Closing the
        # pipe early would let cat exit even without the cleanup callback.
        with self.assertRaises(FileNotFoundError), ExitStack() as cleanup:
            lab = self.open(cleanup)
            proc = lab.spawn(['cat'], stdin=subprocess.PIPE)
            assert proc.stdin is not None
            self.addCleanup(proc.stdin.close)
            self.assertIsNone(proc.poll())
            lab.spawn([self.work / 'absent-service'])
        self.assertEqual(proc.returncode, -signal.SIGTERM)

    def test_timeout_preempts_blocked_executor(self):
        # The shell can kill the driver before an executor joins. The child
        # must die BEFORE the waiting reader is allowed to return, not on exit.
        previous = signal.getsignal(signal.SIGTERM)
        ready, release = Event(), Event()

        def reader():
            ready.set()
            return release.wait(timeout=10)

        with ExitStack() as cleanup, ThreadPoolExecutor(1) as pool:
            lab = self.open(cleanup)
            self.assertEqual(signal.getsignal(signal.SIGTERM), lab.interrupt)
            proc = lab.spawn(['cat'], stdin=subprocess.PIPE)
            assert proc.stdin is not None
            self.addCleanup(proc.stdin.close)
            blocked = pool.submit(reader)
            try:
                self.assertTrue(ready.wait(timeout=3))
                with self.assertRaises(SystemExit) as caught:
                    signal.raise_signal(signal.SIGTERM)
                self.assertEqual(caught.exception.code, 143)
                self.assertEqual(proc.wait(timeout=2), -signal.SIGKILL)
                self.assertFalse(blocked.done())
            finally:
                release.set()
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_timeout_during_spawn(self):
        original = subprocess.Popen

        def interrupted(*args, **kwargs):
            child = original(*args, **kwargs)
            assert child.stdin is not None
            self.addCleanup(child.stdin.close)
            self.addCleanup(child.wait, timeout=2)
            self.addCleanup(child.kill)
            signal.raise_signal(signal.SIGTERM)
            return child

        with ExitStack() as cleanup, patch('subprocess.Popen', interrupted):
            lab = self.open(cleanup)
            self.assertEqual(signal.getsignal(signal.SIGTERM), lab.interrupt)
            with self.assertRaises(SystemExit):
                lab.spawn(['cat'], stdin=subprocess.PIPE)
            child, = lab.processes
            self.assertEqual(child.wait(timeout=2), -signal.SIGKILL)

    def test_exit_releases_producers(self):
        delayed = self.work / 'b.nix.late'
        markers = ['b.nix.before-first', 'b.nix.delay', 'slow']
        with self.assertRaises(SystemExit), ExitStack() as cleanup:
            self.open(cleanup)
            delayed.mkdir()
            for name in markers:
                (self.work / name).touch()
            raise SystemExit(1)
        self.assertFalse(any((self.work / name).exists() for name in markers))
        for source in [self.work / 'a.nix', self.work / 'b.nix', delayed / 'b.nix']:
            for suffix in ('done', 'release'):
                self.assertTrue(source.with_suffix(f'.nix.{suffix}').exists())

    def test_patch_refuses_stale_deployment(self):
        state = self.work / 'k8s'
        state.mkdir(parents=True)
        deployment = state / 'a.json'
        identity = dict(uid='uid-a', resourceVersion='1')
        deployment.write_text(json.dumps(dict(metadata=identity | dict(generation=1, labels={}),
                                              spec=dict(replicas=0))))

        def patch(metadata):
            args = ['', '', str(self.work / 'config'), '', '', '', 'patch', 'deployment/a', '', '']
            with redirect_stdout(StringIO()):
                kubectl([*args, json.dumps(dict(metadata=metadata, spec=dict(replicas=1)))])

        before = deployment.read_bytes()
        with self.assertRaises(AssertionError):
            patch(identity | dict(uid='other'))
        self.assertEqual(deployment.read_bytes(), before)
        patch(identity)
        after = deployment.read_bytes()
        self.assertEqual(json.loads(after)['spec']['replicas'], 1)
        with self.assertRaises(AssertionError):
            patch(identity)
        self.assertEqual(deployment.read_bytes(), after)
