"""Local negative controls. No Nix, database, guest or provider is started."""
from copy import deepcopy
from io import StringIO
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import local
import run
from test_cases import DRAIN, SATURATION, SHARED
from test_evidence import PATRONI, guest, subtest
from test_matrix import HOST, PIN, outputs, target


def retained(target, text):
    def record(directory):
        (directory / 'build.log').touch()
        (directory / 'test.log').write_text(text)
        return {'status': 'already registered', 'target': target}
    return Mock(side_effect=record)


class Receipts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name) / 'job'
        self.identity = {'examples': 'one', 'hydra': PIN, 'phase': 'builds', 'name': 'job'}
        self.registered = local.registered
        self.enterContext(patch.object(local, 'registered'))
        self.enterContext(patch.object(local, 'revision', return_value='one'))
        self.guard = self.enterContext(patch.object(local, 'capacity'))

    def test_lock_excludes_another_owner_and_releases(self):
        with local.scheduled(self.job), self.assertRaises(local.Deferred), local.scheduled(self.job):
            self.fail('second owner entered')
        with local.scheduled(self.job):
            pass

    def test_no_retry_after_nonpass_or_checkout_change(self):
        action = Mock(side_effect=RuntimeError('interrupted'))
        with self.assertRaises(RuntimeError):
            local.step(self.job, self.identity, action)
        with self.assertRaisesRegex(ValueError, 'no pass'):
            local.step(self.job, self.identity, action)
        action.assert_called_once()
        with self.assertRaisesRegex(ValueError, 'checkout changed'):
            local.step(self.job.parent / 'other', dict(self.identity, examples='other'), lambda _: {})

    def test_deferral_is_not_a_failure_or_a_pass(self):
        self.guard.side_effect = local.Deferred('busy')
        action = Mock(side_effect=local.Deferred('busy again'))
        with self.assertRaises(local.Deferred):
            local.step(self.job, self.identity, action)
        action.assert_not_called()
        self.assertFalse(self.job.exists())
        self.guard.side_effect = None
        with self.assertRaises(local.Deferred):
            local.step(self.job, self.identity, action)
        self.assertFalse(self.job.exists())
        app = target('deploy-ec2')
        identity = dict(self.identity, phase='cli', target=app)

        def usage(directory):
            (directory / 'usage').write_text('Usage: command')
            (directory / 'build.log').touch()
            return {'status': 'already registered', 'target': app}
        local.step(self.job, identity, usage)

    def test_prior_result_rechecks_logs_and_registered_output(self):
        target = {'drv': 'case.drv', 'out': 'output'}
        identity = dict(self.identity, target=target)

        def test(directory):
            (directory / 'build.log').write_text('complete')
            (directory / 'test.log').write_text('verified')
            (directory / 'dry-run').touch()
            return {'status': 'newly registered', 'target': target}
        action = Mock(side_effect=test)
        local.step(self.job, identity, action)
        with patch.object(local, 'registered') as check:
            local.step(self.job, identity, action)
            check.assert_called_once_with(target)
        for key in ('examples', 'hydra', 'phase', 'name', 'target'):
            with self.assertRaisesRegex(ValueError, 'stale'):
                local.step(self.job, identity | {key: 'other'}, action)
        receipt = self.job / 'passed.json'
        data = json.loads(receipt.read_text())
        for change in ({'status': 'failed'}, {'target': None}, {'target': dict(target, out='other')}):
            receipt.write_text(json.dumps(data | change))
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                local.step(self.job, identity, action)
        receipt.write_text(json.dumps(data))
        (self.job / 'build.log').write_text('truncated')
        with self.assertRaisesRegex(ValueError, 'changed'):
            local.step(self.job, identity, action)
        action.assert_called_once()

    def test_application_receipts_bind_program_mirror_and_every_installed_provider(self):
        app = target('test-terraform')
        job = dict(self.identity, phase='plans', target=app, program=app['out'] + '/bin/hydra-test-terraform',
                   mirror='/approved', providers={'aws': 'a', 'archive': 'b'})
        files = ['build.log', 'plans.log', 'nixos-ha.providers', 'managed-ec2.providers',
                 'eks-fleet.providers', 'dns.providers', 'nixos-ec2.providers']

        def plans(directory):
            for name in files:
                (directory / name).touch()
            return {'status': 'already registered', 'target': app}

        action = Mock(side_effect=plans)
        local.step(self.job, job, action)
        local.step(self.job, job, action)
        for key in ('program', 'mirror', 'providers'):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'stale'):
                local.step(self.job, job | {key: 'other'}, action)
        receipt = json.loads((self.job / 'passed.json').read_text())
        for missing in files:
            incomplete = {k: v for k, v in receipt['files'].items() if k != missing}
            with self.subTest(file=missing), self.assertRaisesRegex(ValueError, 'incomplete'):
                local.validate(job, receipt, incomplete)
        action.assert_called_once()

    def test_logged_build_checks_store_at_receipt_time_and_again_on_reuse(self):
        app = {'drv': 'job.drv', 'out': str(self.job.parent / 'absent')}
        identity = dict(self.identity, target=app)
        built = json.dumps([{'drvPath': app['drv'], 'outputs': {'out': app['out']}}])
        action = Mock(side_effect=lambda directory: local.build(directory, app, log=True))
        with patch.object(local, 'output', side_effect=['offline plan', built]) as output, \
                patch.object(local, 'registered') as check, patch.object(subprocess, 'run') as log:
            local.step(self.job, identity, action)
            check.assert_called_once_with(app)
            local.step(self.job, identity, action)
            self.assertEqual(check.call_count, 2)
            self.assertEqual(output.call_count, 2)
            for call in output.call_args_list:
                self.assertIn('--offline', call.args)
            log.assert_called_once()
            self.assertEqual(log.call_args.args[0], ['nix', 'log', '--offline', app['drv']])
        action.assert_called_once()

    def test_missing_derivation_does_not_redispatch(self):
        target = {'drv': 'case.drv', 'out': 'output'}
        identity = dict(self.identity, target=target)

        action = retained(target, 'verified')
        local.step(self.job, identity, action)
        for absent in target.values():
            def check_validity(command, *, check):
                self.assertTrue(check)
                self.assertEqual(command[:2], ['nix-store', '--check-validity'])
                if absent in command[2:]:
                    raise subprocess.CalledProcessError(1, command)
            with self.subTest(missing=absent), patch.object(local, 'registered', self.registered), \
                    patch.object(local, 'output', return_value=target['drv']), \
                    patch.object(subprocess, 'run', side_effect=check_validity), \
                    self.assertRaises(subprocess.CalledProcessError):
                local.step(self.job, identity, action)
        action.assert_called_once()

    def test_retained_guest_duration_must_match_its_log(self):
        target = {'drv': 'guest.drv', 'out': 'guest'}
        identity = dict(self.identity, phase='guests', name='grouped-patroni', target=target)

        action = retained(target, '\n'.join(PATRONI))
        local.step(self.job, identity, action)
        local.step(self.job, identity, action)
        receipt = self.job / 'passed.json'
        data = json.loads(receipt.read_text())
        self.assertEqual(data['guest_seconds'], 12.69)
        for value in (True, float('inf'), 0.01, '12.69'):
            receipt.write_text(json.dumps(data | {'guest_seconds': value}))
            with self.subTest(seconds=value), self.assertRaises(ValueError):
                local.step(self.job, identity, action)
        action.assert_called_once()

    def test_retained_guest_rechecks_routing_even_with_matching_digest(self):
        target = {'drv': 'writer.drv', 'out': 'writer'}
        identity = dict(self.identity, phase='guests', name='loss-writer', target=target)
        markers = [subtest('Lose only writer after accepting the first handle'),
                   subtest('New request and independent recovery while writer remains absent'),
                   'Paired Patroni: registration survived promotion; replay and cold signed recovery']

        action = retained(target, '\n'.join(guest(*markers)))
        local.step(self.job, identity, action)
        log = self.job / 'test.log'
        log.write_text('\n'.join(guest(*markers, 'Shared Patroni: both lanes on journal_b')))
        receipt = self.job / 'passed.json'
        data = json.loads(receipt.read_text())
        data['files']['test.log'] = local.digest(log)
        receipt.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'unexpected guest'):
            local.step(self.job, identity, action)
        action.assert_called_once()

    def test_build_and_probe_evidence_on_recording_and_reuse(self):
        for phase, name, valid, stale in [
            ('builds', 'shared-evaluation', SHARED + '\n' + SATURATION, SHARED),
            ('probes', 'drain', DRAIN, ''),
            ('builds', 'fleet-contracts', 'ok', 'BLOCKER: invalid'),
        ]:
            identity = dict(self.identity, phase=phase, name=name, target=target(name))

            with self.subTest(phase=phase, name=name, retained=False):
                bad = self.job.parent / (name + '-bad')
                with self.assertRaises(ValueError):
                    local.step(bad, identity, retained(identity['target'], stale))
                self.assertFalse((bad / 'passed.json').exists())
            with self.subTest(phase=phase, name=name, retained=True):
                directory = self.job.parent / name
                action = retained(identity['target'], valid)
                local.step(directory, identity, action)
                local.step(directory, identity, action)
                log = directory / 'test.log'
                log.write_text(stale)
                receipt = directory / 'passed.json'
                data = json.loads(receipt.read_text())
                data['files']['test.log'] = local.digest(log)
                receipt.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    local.step(directory, identity, action)
                action.assert_called_once()

    def test_inventory_requires_two_identical_captures(self):
        identity = dict(self.identity, phase='inventory')
        for other, value in [('before', '{}'), ('repeat', '{"changed":true}'), ('repeat', '{}')]:
            def capture(directory):
                (directory / 'current.json').write_text('{}')
                (directory / (other + '.json')).write_text(value)
                return {'status': 'compared'}
            if other == 'repeat' and value == '{}':
                local.step(self.job, identity, capture)
                local.step(self.job, identity, Mock(side_effect=AssertionError))
            else:
                with self.assertRaisesRegex(ValueError, 'incomplete|non-deterministic'):
                    local.step(self.job.parent / (other + '-bad'), identity, capture)

    def test_no_old_or_logless_pass(self):
        target = {'drv': 'case.drv', 'out': 'output'}
        result = {'status': 'already registered', 'target': target}
        for phase in ('builds', 'guests', 'probes', 'candidate', 'admission'):
            identity = dict(self.identity, phase=phase, target=target)
            with self.subTest(phase=phase), self.assertRaises(ValueError):
                local.validate(identity, result, {'build.log': 'a'})
        with self.assertRaisesRegex(ValueError, 'unknown phase'):
            local.validate(dict(self.identity, phase='public', target=target), result, {'build.log': 'a', 'test.log': 'b'})


class Selection(unittest.TestCase):
    def test_missing_memory_pressure_defers_admission(self):
        with patch.object(local, 'output', return_value=''), \
                patch.object(Path, 'read_text', side_effect=['MemAvailable: 48000000 kB', FileNotFoundError()]), \
                self.assertRaises(local.Deferred):
            local.capacity()

    def test_cases_require_exact_names(self):
        for bad in [['..'], ['gateway', 'gateway'], ['strict']]:
            with self.assertRaises(ValueError):
                run.select(run.PROBES, bad)
        self.assertEqual(run.select(run.PROBES, []), list(run.PROBES))

    def test_retired_phase_is_not_a_command(self):
        with patch('sys.argv', ['run.py', 'public', '--state', '.']), patch('sys.stderr', new_callable=StringIO) as err:
            with self.assertRaises(SystemExit):
                run.main()
        self.assertIn('invalid choice', err.getvalue())

    def test_all_builds_and_guests_use_the_repeated_inventory(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = SimpleNamespace(state=state, phase='builds', names=[])
        data = outputs(run.matrix.read_scenarios())
        selected = data['checks'][HOST] | data['packages'][HOST] | data['optIn']
        self.enterContext(patch.dict(os.environ))
        self.enterContext(patch.object(run, 'revision', return_value='head'))
        self.enterContext(patch.object(local, 'revision', return_value='head'))
        self.enterContext(patch.object(local, 'capacity'))
        self.enterContext(patch.object(run.compare, 'check_plan'))
        self.enterContext(patch.object(run.compare, 'locked_pin', return_value=PIN))
        self.enterContext(patch.object(run.compare, 'check_fixture', return_value={}))
        self.enterContext(patch.object(run, 'capacity'))
        self.enterContext(patch.object(run.matrix, 'capacity'))
        evaluate = self.enterContext(patch.object(run.matrix, 'evaluate', side_effect=[deepcopy(data), deepcopy(data)]))
        fixture = self.enterContext(patch.object(run, 'fixture', side_effect=lambda name, *_: target(name)))
        jobs = []

        def dispatch(path, identity, action, gib=0):
            if identity['phase'] == 'inventory':
                return local.step(path, identity, action)
            self.assertEqual(path, state / 'head' / args.phase / identity['name'])
            self.assertEqual(identity['phase'], args.phase)
            self.assertIs(action.func, run.build)
            self.assertEqual(action.keywords, {'target': identity['target'], 'gib': gib, 'log': True})
            jobs.append((identity['name'], identity['target'], gib))

        step = self.enterContext(patch.object(run, 'step', side_effect=dispatch))
        run.run(args)
        self.assertEqual(len(jobs), 66)
        self.assertEqual(jobs, [(n, selected[n], 0) for n in sorted(selected) if n not in run.GUESTS])
        fixture.assert_not_called()
        for capture in ('current', 'repeat'):
            raw = json.loads((state / 'head/inventory' / (capture + '.json')).read_text())
            self.assertEqual(raw, data | {'contracts': {}})
        jobs.clear()
        args.phase = 'guests'
        run.run(args)
        self.assertEqual(len(jobs), 19)
        self.assertEqual(jobs, [(n, selected[n], gib) for n, gib in run.INVENTORY_GUESTS.items()] +
                         [(n, target(n), gib) for n, gib in run.PRIVATE_GUESTS.items()])
        self.assertEqual([c.args[0] for c in fixture.call_args_list], list(run.PRIVATE_GUESTS))
        jobs.clear()
        args.phase = 'probes'
        run.run(args)
        self.assertEqual(jobs, [(n, target(n), 0) for n in run.PROBES])
        for phase, name in [('builds', 'eks-fleet-k3s-load'), ('builds', 'ha-roster'), ('guests', 'postgres-linkage')]:
            args.phase, args.names = phase, [name]
            with self.subTest(phase=phase, name=name), self.assertRaisesRegex(ValueError, 'unknown'):
                run.run(args)
        args.phase, args.names = 'builds', ['postgres-linkage']
        jobs.clear()
        run.run(args)
        self.assertEqual(jobs, [('postgres-linkage', data['optIn']['postgres-linkage'], 0)])
        args.phase, args.names = 'cli', []
        with patch.object(run.matrix, 'output', side_effect=lambda *args: args[-1].removesuffix('.drv')):
            step.side_effect = None
            step.reset_mock()
            run.run(args)
        self.assertEqual([c.args[0].relative_to(state / 'head').as_posix() for c in step.call_args_list], [
            'inventory', 'cli/check-ec2-termination', 'cli/deploy-ec2', 'cli/deploy-eks-fleet', 'builds/fleet-contracts'])
        self.assertEqual(step.call_args.args[1]['target'], selected['fleet-contracts'])
        self.assertEqual(step.call_args.args[1]['phase'], 'builds')
        step.side_effect = dispatch
        repeat = state / 'head/inventory/repeat.json'
        changed = json.loads(repeat.read_text())
        del changed['optIn']['postgres-linkage']
        repeat.write_text(json.dumps(changed, indent=2, sort_keys=True) + '\n')
        with self.assertRaisesRegex(ValueError, 'changed evidence'):
            run.run(args)
        self.assertEqual(evaluate.call_count, 2)

    def test_private_fixtures_check_capacity_before_evaluation_and_cannot_alias(self):
        public = {'drv': '/nix/store/' + 'a' * 32 + '-small.drv', 'out': '/nix/store/' + 'b' * 32 + '-small'}
        private = {k: v.replace('small', 'full') for k, v in public.items()}
        self.assertEqual(run.PRIVATE_GUESTS['ha-roster'], 68)
        self.assertEqual(run.PRIVATE_GUESTS['eks-roster'], 60)
        for name, gib in (run.PRIVATE_GUESTS | dict.fromkeys(run.PROBES, 0)).items():
            with patch.object(run, 'capacity', side_effect=local.Deferred('busy')) as guard, \
                    patch.object(run, 'evaluate') as evaluate, self.assertRaises(local.Deferred):
                run.fixture(name, PIN, [public])
            guard.assert_called_once_with(gib)
            evaluate.assert_not_called()
            with patch.object(run, 'capacity'), patch.object(run, 'evaluate', return_value=private) as evaluate:
                self.assertEqual(run.fixture(name, PIN, [public]), private)
                self.assertEqual(evaluate.call_args.kwargs['PROBE_NAME'], name)
                self.assertEqual(json.loads(evaluate.call_args.kwargs['HYDRA_PIN']), PIN)
                for key in public:
                    evaluate.return_value = private | {key: public[key]}
                    with self.subTest(case=name, alias=key), self.assertRaisesRegex(ValueError, 'duplicate'):
                        run.fixture(name, PIN, [public])

    def test_lock_requires_one_exact_pin(self):
        original = {'owner': 'ConnorBaker', 'repo': 'hydra', 'type': 'github', 'rev': PIN['rev']}
        node = {'original': original, 'locked': original | PIN}
        nodes = {'hydra': node, 'root': {'inputs': {'hydra': 'hydra'}}}

        def read(entries):
            lock = json.dumps({'root': 'root', 'nodes': entries})
            with patch.object(Path, 'read_text', return_value=lock):
                return run.compare.locked_pin()

        self.assertEqual(read(nodes), PIN)
        with self.assertRaises(ValueError):
            read(nodes | {'other': node})
        for change in ({'rev': '2' * 40}, {'narHash': ''}, {'owner': 'other'}, {'repo': 'other'}):
            with self.assertRaises(ValueError):
                read(nodes | {'hydra': node | {'locked': node['locked'] | change}})


class Applications(unittest.TestCase):
    def test_application_checks_registration_before_dispatch_and_keeps_usage_deadline(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        job = {'phase': 'cli', 'program': '/synthetic/bin/hydra-deploy-ec2', 'target': target('deploy-ec2')}
        self.enterContext(patch.object(run.matrix, 'build'))
        check = self.enterContext(patch.object(run.matrix, 'registered', side_effect=ValueError('missing output')))
        call = self.enterContext(patch.object(subprocess, 'run'))
        with self.assertRaisesRegex(ValueError, 'missing output'):
            run.matrix.application(directory, job)
        call.assert_not_called()
        check.side_effect = None
        call.return_value = subprocess.CompletedProcess([], 2, b'', b'Usage: deploy')
        run.matrix.application(directory, job)
        self.assertEqual(call.call_args.kwargs['timeout'], 20)
        self.assertEqual((directory / 'usage').read_bytes(), b'Usage: deploy')
        for status, out, err in [(0, b'', b'Usage:'), (2, b'output', b'Usage:'), (2, b'', b'error')]:
            call.return_value = subprocess.CompletedProcess([], status, out, err)
            with self.assertRaisesRegex(ValueError, 'unexpected no-argument'):
                run.matrix.application(directory, job)

    def test_evaluation_and_receipt_use_the_same_store(self):
        with patch.object(local, 'output', return_value='{}') as call:
            local.evaluate('--expr', '{}')
        args = call.call_args.args
        self.assertEqual(args[:2], ('nix', 'eval'))
        self.assertIn('--offline', args)
        self.assertEqual(args[args.index('--eval-store') + 1], 'auto')
        self.assertEqual(args[args.index('--max-jobs') + 1], '0')
