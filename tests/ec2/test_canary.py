"""Exercise the provisioner-to-receiver file handoff with a simulated transport."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import distributed as d
import recover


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
            with self.assertRaisesRegex(AssertionError, 'invalid metadata'):
                recover.check_instance(plan)

    def fleet(self, wire='b' * 64):
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        io = Mock(state=state, control='ctl')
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
            self.assertIn('127.0.0.1:8082/api/v1/jobsets/demo/', cmd)
            lane, path = cmd.split('/demo/')[1].split('/', 1)
            rid, epoch = {'a': (1, '21'), 'b': (1001, '23')}[lane]
            if payload is not None:
                self.assertIn(path, ('trigger', 'trigger/lookup'))
                nonce = recover.read(state / 'canary.json')['nonce']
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
            selection = dict(name=['ci', 'job'], output='out')
            build = dict(status='succeeded', selection=selection, reportedPath='/nix/store/' + '0'*32 + '-hydra-fleet-' + lane)
            build.update(io.override.pop((controller, lane, 'build'), {}))
            item = dict(id=rid, evaluation=dict(status='succeeded'), status='succeeded', builds=[build])
            return json.dumps(dict(project='demo', name=lane, epoch=epoch, run=item, selections=[selection])) + "\n200"

        io.run.side_effect = run
        return io

    def exercise(self, wire, profile=None, fault=('a', 'after')):
        io = self.fleet(wire)
        state, io.fault = io.state, fault
        with self.assertRaises(TimeoutError):
            d.canary(io)
        original = recover.read(state / 'canary.json')
        lane, stage = fault
        self.assertEqual(lane in io.triggers, stage == 'after')
        self.assertFalse((state / f'canary-{lane}.json').exists())
        self.assertEqual((state / 'canary-a.json').exists(), lane == 'b')
        io.fault = None
        io.lookups.clear()
        accepted, attempted = list(io.triggers), io.posts.copy()
        result = d.canary(io)
        self.assertEqual([(ctl, k) for ctl, k, n in io.lookups if n == len(attempted)],
                         [(ctl, k) for k in accepted for ctl in io.operator.controls])
        self.assertEqual(original, recover.read(state / 'canary.json'))
        self.assertEqual(io.posts[len(attempted):2 * len(attempted)], attempted)
        self.assertEqual(io.operator.apply.call_args_list, [call('checkpoint', renderer='ctl'),
                                                            call('verify-settled', renderer='ctl')])
        io.lookups.clear()
        count = len(io.posts)
        self.assertEqual(result, d.canary(io))
        self.assertEqual(io.lookups[:4], [(ctl, k, count) for k in 'ab' for ctl in io.operator.controls])
        self.assertEqual(io.reads, {(ctl, k) for k in 'ab' for ctl in io.operator.controls})
        self.assertEqual({(ctl, k) for ctl, k, _ in io.posts[count:]}, io.reads)
        self.assertEqual(set(io.triggers), set('ab'))
        io.admissions.assert_called_once()
        if profile is not None:
            # These are the files the real operator just wrote. No root or issuer.
            (state / 'profiles.json').write_text(json.dumps(profile))
            self.assertEqual(recover.check_inputs(state), (profile, result))
            foreign = {lane: p | {'cache': 'http://other.invalid/cache'} for lane, p in profile['profiles'].items()}
            (state / 'profiles.json').write_text(json.dumps(profile | {'profiles': foreign}))
            with self.assertRaisesRegex(AssertionError, 'foreign profile'):
                recover.check_inputs(state)

    def test_interrupted_pair(self):
        for fault in [('a', 'before'), ('b', 'before'), ('b', 'after')]:
            with self.subTest(fault=fault):
                self.exercise('c' * 64, fault=fault)

    def refuse(self, io, error, posts=0):
        io.posts.clear()
        io.lookups.clear()
        io.operator.apply.reset_mock()
        io.admissions.reset_mock()
        with patch.object(d, 'publish') as write, self.assertRaisesRegex((AssertionError, SystemExit, TimeoutError), error):
            d.canary(io)
        write.assert_not_called()
        io.operator.apply.assert_not_called()
        io.admissions.assert_not_called()
        self.assertEqual(len(io.posts), posts)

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
        for suffix in ('a', 'b', 'complete'):
            path = io.state / f'canary-{suffix}.json'
            d.publish(path, {})
            self.refuse(io, 'missing canary intent')
            path.unlink()
        (io.state / 'canary.json').symlink_to('missing')
        self.refuse(io, 'private operator')

    def test_malformed_local_evidence(self):
        io = self.fleet()
        result = d.canary(io)
        a, b, complete = [io.state / f'canary-{suffix}.json' for suffix in ('a', 'b', 'complete')]
        original = recover.read(b)
        intent = io.state / 'canary.json'
        saved = recover.read(intent)
        for change, error in [(dict(wireHistory='d' * 64), 'completed pair'), (dict(nonce='!'), 'invalid canary')]:
            intent.write_text(json.dumps(saved | change))
            self.refuse(io, error)
        intent.write_text(json.dumps(saved))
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
                io.fault = lane, fault
                self.refuse(io, error)
            io.fault = None
            for change, error in [(dict(epoch='24'), 'changed canary identity'),
                                  (dict(replayed=False), 'unexpected receipt')]:
                io.override = {('ctl', lane, 'trigger/lookup'): change}
                self.refuse(io, error)
            # Even if the lookup agreed, a fresh acceptance under that same
            # handle must fail on the first POST, not after a second replay.
            io.override = {('ctl', lane, 'trigger'): dict(replayed=False)}
            self.refuse(io, 'unexpected receipt', 1 if lane == 'a' else 2)
            io.override.clear()

    def test_failed_lookup_after_lost_b(self):
        io = self.fleet()
        io.fault = 'b', 'after'
        with self.assertRaises(TimeoutError):
            d.canary(io)
        io.fault = 'b', 'missing'
        self.refuse(io, 'unexpected status 404')
        self.assertEqual(io.lookups, [('ctl', 'a', 0), ('peer', 'a', 0), ('ctl', 'b', 0)])
        io.fault = None
        io.override = {('ctl', 'b', 'trigger'): dict(replayed=False)}
        self.refuse(io, 'unexpected receipt', 2)

    def test_unrelated_registration_is_not_a_replay_target(self):
        io = self.fleet()
        io.fault = 'b', 'before'
        with self.assertRaises(TimeoutError):
            d.canary(io)
        io.fault = None
        io.observe.return_value['source_b'].append('c' * 64)
        self.refuse(io, 'unexpected status 404')
        self.assertEqual(io.lookups, [('ctl', 'a', 0), ('peer', 'a', 0), ('ctl', 'b', 0)])

    def test_impossible_registration_prefix(self):
        io = self.fleet()
        io.fault = 'a', 'before'
        with self.assertRaises(TimeoutError):
            d.canary(io)
        io.fault = None
        progress = io.observe.return_value
        for db in ('ledger_a', 'ledger_b', 'managed', 'journal_a', 'journal_b', 'source_b'):
            with self.subTest(db=db), patch.dict(progress, {db: ['b' * 64]}):
                self.refuse(io, 'inconsistent canary progress')
                self.assertFalse(io.lookups)
        with patch.dict(progress, source_a=['a' * 64], source_b=['b' * 64]):
            self.refuse(io, 'inconsistent canary progress')  # no A witness before B
        io.fault = 'b', 'before'
        with self.assertRaises(TimeoutError):
            d.canary(io)
        io.fault = None
        for bad in (dict(source_a=[]), dict(source_a=['a' * 64, 'b' * 64]), dict(ledger_b=['c' * 64]),
                    dict(managed=['c' * 64]), dict(journal_b=['c' * 64]),
                    dict(ledger_a=['a' * 64], managed=['c' * 64])):
            with patch.dict(progress, bad):
                self.refuse(io, 'inconsistent canary progress')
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
        (io.state / 'canary-complete.json').unlink()
        (io.state / 'canary-b.json').unlink()
        io.override = {('peer', 'b', 'trigger/lookup'): dict(runId=1002)}
        self.refuse(io, 'lookup changed')

    def test_new_acceptance_requires_peer_lookup_before_replay(self):
        io = self.fleet()
        io.override = {('peer', 'a', 'trigger/lookup'): dict(epoch='24')}
        with self.assertRaisesRegex(AssertionError, 'lookup changed'):
            d.canary(io)
        self.assertEqual([(ctl, k) for ctl, k, _ in io.posts], [('ctl', 'a')])
        self.assertFalse((io.state / 'canary-a.json').exists())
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
