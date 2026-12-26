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

from .fake_kubectl import main as kubectl
from .provision import prepare_sources
from .runtime import Lab


class Runtime(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / 'two lanes'

    def open(self, cleanup, *, parallel=None, **flags):
        defaults = dict(load=False, expansion=False, historical_reads=False, handover=False,
                        outage=False, entry=False, fallback=False, shutdown=False, charged_stop=False,
                        accounting=False, upgrading=False, old_stream=False, shared=False,
                        listener_drain=False, gateway_lookup=False)
        data = dict(migration='installed', parallel_journal=parallel, checkpoint=None,
                    profile=None, reverse=None, budget=None, additions=[])
        return Lab.open(Inputs(paths={}, flags=defaults | flags, data=data), cleanup, self.work, '/unused')

    def test_sources(self):
        for label, settings in [('old', dict(handover=True, old_stream=True)),
                                ('new', dict(handover=True, shared=True)),
                                ('placeholder', dict(old_stream=True, parallel='conflict'))]:
            with self.subTest(label=label), ExitStack() as cleanup:
                lab = self.open(cleanup, **settings)
                sources = prepare_sources(lab)
                self.assertEqual(list(sources), ['a', 'b'])
                for lane, spec in sources.items():
                    self.assertEqual(Path(spec['source']).read_text(), f'{label}-{lane}\n')
                    self.assertTrue((self.work / f'{lane}.nix.release').exists())
                    if lab.options.legacy_disposition:
                        self.assertEqual(spec['evaluationArgs'], ['--impure', '--workers', '2', '--force-recurse',
                                                                  '--no-instantiate', '--deterministic-reports'])
                    else:
                        self.assertNotIn('evaluationArgs', spec)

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
