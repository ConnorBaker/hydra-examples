"""Exercise the provisioner-to-receiver file handoff with a simulated transport."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import distributed as d
import recover
import runner


class Canary(unittest.TestCase):
    def test_canary_crash_after_acceptance(self):
        self.exercise('b' * 64)

    @patch('recover.HTTPConnection')
    def test_receiver_metadata(self, http):
        response = http.return_value.getresponse.return_value.__enter__.return_value
        response.getheader.return_value = 'Google'
        for provider, instance, account in [
            ('azure', 'abc00000-0000-0000-0000-000000000000', '2bc00000-0000-0000-0000-000000000001'),
            ('gcp', '12345678901234567890', 'demo-project'),
        ]:
            plan = dict(provider=provider, instanceId=instance, account=account, receiver_ipv4='10.9.0.5')
            response.status = 200
            metadata = [instance.encode(), account.encode(), b'10.9.0.5']
            response.read.side_effect = metadata
            recover.check_instance(plan)
            http.assert_called_with('169.254.169.254', timeout=3)
            path = ('/computeMetadata/v1/instance/id' if provider == 'gcp' else
                    '/metadata/instance/compute/vmId?api-version=2025-04-07&format=text')
            headers = {'Metadata': 'true'} if provider == 'azure' else {'Metadata-Flavor': 'Google'}
            http.return_value.request.assert_any_call('GET', path, headers=headers)
            for key in ('instanceId', 'account', 'receiver_ipv4'):
                response.read.side_effect = metadata
                with self.assertRaisesRegex(AssertionError, 'wrong receiver ' + key):
                    recover.check_instance(plan | {key: 'other'})
            response.status = 302
            self.assertRaisesRegex(AssertionError, 'invalid metadata', recover.check_instance, plan)

    def fleet(self, wire='b' * 64, *, project='demo', selection=None, names=None):
        selection = selection or dict(name=['ci', 'job'], output='out')
        names = names or {k: 'hydra-fleet-' + k for k in 'ab'}
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        io = Mock(state=state, control='ctl', intent=state / 'canary.json', complete=state / 'canary-complete.json')
        io.witness = {k: state / f'canary-{k}.json' for k in 'ab'}
        io.checked.return_value = io.admissions.return_value = dict(wireHistory=wire)
        io.operator.controls = ['ctl', 'peer']
        # Directory advertisements are not work. Source progress survives
        # losing a reply (and even losing every local canary file).
        io.observe.return_value = d.empty_progress() | {'directory': {'a' * 64: ['1', 'b' * 64]}}
        io.registrations = {name: {} for name in io.operator.controls}
        io.triggers = io.registrations[io.control]
        io.posts, io.lookups, io.reads = [], [], set()
        io.fault, io.override = None, {}

        def run(controller, cmd, payload):
            url = cmd.split()[-1]
            if url.endswith('/ready'):
                self.assertIsNone(payload)
                self.assertNotIn('--json', cmd)
                if io.fault == (controller, url.split('/')[-2], 'ready'):
                    raise TimeoutError('probe failed')
                self.assertIn(url, [f'http://127.0.0.1:8080/api/v1/jobsets/{project}/{k}/ready' for k in 'ab'])
                return io.override.pop((controller, url.split('/')[-2], 'ready'), '{"ready":true}\n200')
            base = f'http://127.0.0.1:8082/api/v1/jobsets/{project}/'
            self.assertTrue(url.startswith(base), url)
            lane, path = url.removeprefix(base).split('/', 1)
            rid, epoch = {'a': (1, '21'), 'b': (1001, '23')}[lane]
            if payload is not None:
                self.assertIn(path, ('trigger', 'trigger/lookup'))
                nonce = recover.read(io.intent)['nonce']
                self.assertEqual(payload, dict(triggerId=f'v2-{wire}-canary-{lane}-{nonce}', force=True))
                self.assertIs(payload['force'], True)
                registry = io.registrations[controller]
                replay = lane in registry
                if path == 'trigger':
                    io.posts.append((controller, lane, payload.copy()))
                    if io.fault == (lane, 'before'):
                        raise TimeoutError()
                    if not replay:
                        for replica in io.registrations.values():
                            replica[lane] = payload.copy()
                        io.observe.return_value['source_' + lane].append(lane * 64)
                    if io.fault == (lane, 'after'):
                        raise TimeoutError()
                else:
                    io.lookups.append((controller, lane, len(io.posts)))
                    if io.fault == (lane, 'timeout'):
                        raise TimeoutError()
                    if not replay or io.fault == (lane, 'missing'):
                        return '{}\n404'
                self.assertEqual(payload, registry[lane])
                data = dict(accepted=True, durable=True, replayed=replay, runId=rid, epoch=epoch)
                data.update(io.override.pop((controller, lane, path), {}))
                return json.dumps(data) + ('\n202' if path == 'trigger' else '\n200')
            self.assertEqual(path, f'runs/{epoch}/{rid}')
            io.reads.add((controller, lane))
            build = dict(status='succeeded', selection=selection, reportedPath='/nix/store/' + '0'*32 + '-' + names[lane])
            build.update(io.override.pop((controller, lane, 'build'), {}))
            item = dict(id=rid, evaluation=dict(status='succeeded'), status='succeeded', builds=[build])
            return json.dumps(dict(project=project, name=lane, epoch=epoch, run=item, selections=[selection])) + "\n200"

        io.run.side_effect = run
        return io

    def interrupt(self, io, lane, stage):
        with patch.object(io, 'fault', (lane, stage)):
            self.assertRaises(TimeoutError, d.canary, io)
        self.assertEqual(lane in io.triggers, stage == 'after')
        self.assertFalse(io.witness[lane].exists())
        self.assertEqual(io.witness['a'].exists(), lane == 'b')

    def exercise(self, wire, profile=None, fault=('a', 'after')):
        io = self.fleet(wire)
        self.interrupt(io, *fault)
        original = recover.read(io.intent)
        io.lookups.clear()
        accepted, attempted = list(io.triggers), io.posts.copy()
        result = d.canary(io)
        self.assertEqual([(ctl, k) for ctl, k, n in io.lookups if n == len(attempted)],
                         [(ctl, k) for k in accepted for ctl in io.operator.controls])
        self.assertEqual(original, recover.read(io.intent))
        self.assertEqual(io.posts[len(attempted):2 * len(attempted)], attempted)
        self.assertEqual(io.operator.apply.call_args_list, [call('checkpoint', renderer='ctl'),
                                                            call('verify-settled', renderer='ctl')])
        io.lookups.clear()
        count = len(io.posts)
        self.assertEqual(result, d.canary(io))
        pairs = [(ctl, k) for k in 'ab' for ctl in io.operator.controls]
        self.assertEqual(io.lookups[:4], [(ctl, k, count) for ctl, k in pairs])
        self.assertEqual(io.reads, set(pairs))
        self.assertEqual({(ctl, k) for ctl, k, _ in io.posts[count:]}, io.reads)
        self.assertEqual(set(io.triggers), set('ab'))
        io.admissions.assert_called_once()
        if profile is not None:
            # These are the files the real operator just wrote. No root or issuer.
            profiles = io.state / 'profiles.json'
            profiles.write_text(json.dumps(profile))
            self.assertEqual(recover.check_inputs(io.state), (profile, result))
            foreign = {lane: p | {'cache': 'http://other.invalid/cache'} for lane, p in profile['profiles'].items()}
            profiles.write_text(json.dumps(profile | {'profiles': foreign}))
            self.assertRaisesRegex(AssertionError, 'foreign profile', recover.check_inputs, io.state)

    def test_workload_canary(self):
        names = dict(a='catalog-manual', b='catalog-index')
        selection = dict(name=['release', 'artifact'], output='out')
        workload = dict(jobs={k: dict(name=v) for k, v in names.items()})
        self.enterContext(patch.multiple(runner, PROJECT='catalog', WORKLOAD=workload, SELECTION=selection))
        io = self.fleet(project='catalog', selection=selection, names=names)
        self.interrupt(io, 'b', 'after')
        # A lost B reply is not a missing registration. Lookup precedes replay.
        with patch.object(io, 'fault', ('peer', 'b', 'ready')):
            result = d.canary(io)
        self.assertTrue(result['runs']['b']['path'].endswith('-catalog-index'))
        self.assertEqual(result, d.canary(io))
        io.override = {('peer', 'b', 'build'): dict(reportedPath=result['runs']['a']['path'])}
        self.refuse(io, 'wrong workload output')
        result['runs']['b']['path'] += '-other'
        io.complete.write_text(json.dumps(result))
        self.refuse(io, 'historical handle')
        self.assertFalse(io.lookups)

    def test_unready_before_new_registration(self):
        for host in ('ctl', 'peer'):
            for lane in 'ab':
                io = self.fleet()
                io.override[host, lane, 'ready'] = '{"ready":false}\n200'
                self.refuse(io, 'not ready')
                self.assertFalse(io.intent.exists())
        io = self.fleet()
        self.interrupt(io, 'b', 'before')
        intent = io.intent.read_bytes()
        with patch.object(io, 'fault', ('peer', 'b', 'ready')):
            self.refuse(io, 'probe failed')
        for reply, error in [('{"ready":true}\n302', 'unexpected status 302'), ('{"ready":1}\n200', 'not ready')]:
            io.override['peer', 'b', 'ready'] = reply
            self.refuse(io, error)
            self.assertEqual(io.lookups, [('ctl', 'a', 0), ('peer', 'a', 0)])
            self.assertEqual(io.intent.read_bytes(), intent)
        result = d.canary(io)
        with patch.object(io, 'fault', ('peer', 'b', 'ready')):
            self.assertEqual(d.canary(io), result)

    def test_interrupted_pair(self):
        for fault in [('a', 'before'), ('b', 'before'), ('b', 'after')]:
            with self.subTest(fault=fault):
                self.exercise('c' * 64, fault=fault)

    def refuse(self, io, error, posts=''):
        io.posts.clear()
        io.lookups.clear()
        io.operator.apply.reset_mock()
        io.admissions.reset_mock()
        with patch.object(d, 'publish') as write:
            self.assertRaisesRegex((AssertionError, SystemExit, TimeoutError), error, d.canary, io)
        write.assert_not_called()
        io.operator.apply.assert_not_called()
        io.admissions.assert_not_called()
        self.assertEqual([(ctl, k) for ctl, k, _ in io.posts], [('ctl', k) for k in posts])

    def test_lost_intent(self):
        io = self.fleet()
        d.canary(io)
        for path in io.state.iterdir():
            path.unlink()
        self.refuse(io, 'fresh fleet')  # no local evidence at all
        for db in ('source_a', 'source_b', 'managed', 'journal_b', 'ledger_a'):
            io.observe.return_value = d.empty_progress() | {db: ['c' * 64]}
            self.refuse(io, 'fresh fleet')
        io.observe.return_value = d.empty_progress()
        for path in (*io.witness.values(), io.complete):
            d.publish(path, {})
            self.refuse(io, 'missing canary intent')
            path.unlink()
        io.intent.symlink_to('missing')
        self.refuse(io, 'private operator')

    def test_malformed_local_evidence(self):
        io = self.fleet()
        result = d.canary(io)
        a, b, complete = io.witness['a'], io.witness['b'], io.complete
        original = recover.read(b)
        saved = recover.read(io.intent)
        for change, error in [(dict(wireHistory='d' * 64), 'completed pair'), (dict(nonce='!'), 'invalid canary')]:
            io.intent.write_text(json.dumps(saved | change))
            self.refuse(io, error)
        io.intent.write_text(json.dumps(saved))
        for change in [dict(epoch='200'), dict(runId=1), dict(runId=1001.0), dict(force=1), dict(force=False),
                       dict(triggerId=original['triggerId'][:-1]), dict(triggerId=recover.read(a)['triggerId']),
                       dict(extra=True)]:
            with self.subTest(change=change):
                b.write_text(json.dumps(original | change))
                self.refuse(io, 'historical handle')
                self.assertFalse(io.lookups)
        b.write_text(json.dumps(original))
        for change in [dict(force=1), dict(epoch='22'), dict(runId=1001.0), dict(triggerId='foreign'),
                       dict(path='/nix/store/' + '1' * 32 + '-hydra-fleet-b')]:
            with self.subTest(change=change):
                runs = dict(result['runs'], b=result['runs']['b'] | change)
                complete.write_text(json.dumps(dict(result, runs=runs)))
                self.refuse(io, 'historical handle|changed canary result')
        complete.write_text('null')
        self.refuse(io, 'invalid canary result')
        complete.write_text(json.dumps(dict(result, wireHistory='c' * 64)))
        self.refuse(io, 'completed pair')
        complete.write_text(json.dumps(result))
        b.unlink()
        self.refuse(io, 'completed pair')
        complete.unlink()
        d.publish(b, original)
        a.unlink()
        self.refuse(io, 'missing earlier')

    def test_preflight_both_before_replay(self):
        io = self.fleet()
        d.canary(io)
        for lane in 'ab':
            for fault, error in [('missing', 'unexpected status 404'), ('timeout', '^$')]:
                with patch.object(io, 'fault', (lane, fault)):
                    self.refuse(io, error)
            for change, error in [(dict(epoch='24'), 'changed canary identity'),
                                  (dict(replayed=False), 'unexpected receipt')]:
                io.override = {('ctl', lane, 'trigger/lookup'): change}
                self.refuse(io, error)
            # Even if the lookup agreed, a fresh acceptance under that same
            # handle must fail on the first POST, not after a second replay.
            io.override = {('ctl', lane, 'trigger'): dict(replayed=False)}
            self.refuse(io, 'unexpected receipt', posts='a' if lane == 'a' else 'ab')
            self.assertFalse(io.override)

    def missing_b(self, io):
        self.refuse(io, 'unexpected status 404')
        self.assertEqual(io.lookups, [('ctl', 'a', 0), ('peer', 'a', 0), ('ctl', 'b', 0)])

    def test_failed_lookup_after_lost_b(self):
        io = self.fleet()
        self.interrupt(io, 'b', 'after')
        with patch.object(io, 'fault', ('b', 'missing')):
            self.missing_b(io)
        io.override = {('ctl', 'b', 'trigger'): dict(replayed=False)}
        self.refuse(io, 'unexpected receipt', posts='ab')

    def test_unrelated_registration_is_not_a_replay_target(self):
        io = self.fleet()
        self.interrupt(io, 'b', 'before')
        io.observe.return_value['source_b'].append('c' * 64)
        self.missing_b(io)

    def test_impossible_registration_prefix(self):
        io = self.fleet()
        self.interrupt(io, 'a', 'before')
        progress = io.observe.return_value

        def inconsistent(**changes):
            with self.subTest(progress=changes), patch.dict(progress, changes):
                self.refuse(io, 'inconsistent canary progress')
                self.assertFalse(io.lookups)

        for db in ('ledger_a', 'ledger_b', 'managed', 'journal_a', 'journal_b', 'source_b'):
            inconsistent(**{db: ['b' * 64]})
        inconsistent(source_a=['a' * 64], source_b=['b' * 64])  # no A witness before B
        self.interrupt(io, 'b', 'before')
        inconsistent(source_a=[])
        inconsistent(source_a=['a' * 64, 'b' * 64])
        for db in ('ledger_b', 'managed', 'journal_b'):
            inconsistent(**{db: ['c' * 64]})
        inconsistent(ledger_a=['a' * 64], managed=['c' * 64])
        # A alone can occupy both physical journals and shared execution.
        progress.update(ledger_a=['a' * 64], journal_a=['b' * 64], journal_b=['c' * 64], managed=['d' * 64])
        result = d.canary(io)
        progress['source_a'].append('e' * 64)  # unrelated work after both witnesses
        self.assertEqual(d.canary(io), result)

    def test_peer_disagreement_before_any_replay(self):
        io = self.fleet()
        d.canary(io)
        with patch.dict(io.registrations['peer'], clear=False):
            del io.registrations['peer']['b']
            self.refuse(io, 'unexpected status 404')
        io.override = {('peer', 'a', 'trigger/lookup'): dict(epoch='24')}
        self.refuse(io, 'lookup changed')
        io.override = {('peer', 'b', 'build'): dict(reportedPath='/nix/store/' + '1' * 32 + '-hydra-fleet-b')}
        self.refuse(io, 'changed canary result')
        # Same barrier when B's durable original reply was lost.
        io.complete.unlink()
        io.witness['b'].unlink()
        io.override = {('peer', 'b', 'trigger/lookup'): dict(runId=1002)}
        self.refuse(io, 'lookup changed')

    def test_new_acceptance_requires_peer_lookup_before_replay(self):
        io = self.fleet()
        io.override = {('peer', 'a', 'trigger/lookup'): dict(epoch='24')}
        self.assertRaisesRegex(AssertionError, 'lookup changed', d.canary, io)
        self.assertEqual([(ctl, k) for ctl, k, _ in io.posts], [('ctl', 'a')])
        self.assertFalse(io.witness['a'].exists())
        self.assertEqual(set(d.canary(io)['runs']), {'a', 'b'})

    def check_plan(self, plan):
        receivers = recover.read(plan)['receivers']
        self.assertEqual(set(receivers), {'paired', 'shared'})
        for profile in receivers.values():
            self.exercise(profile['profiles']['a']['managedWarmQueue']['wireHistory'], profile)


if __name__ == '__main__':
    # The plan command passes one synthetic OpenTofu/Nix result at a time.
    case = Canary()
    try:
        case.check_plan(Path(sys.argv[1]))
    finally:
        case.doCleanups()
