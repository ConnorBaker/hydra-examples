"""Only synthetic files and a scripted issuer; no Nix, AWS, PostgreSQL or root."""
import json
from subprocess import CompletedProcess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import recover

WIRE = 'a' * 64
NONCE = 'b' * 20
KEY = 'artifacts-1:' + 'A' * 43 + '='
RANGES = [{'authority': 'lane-a', 'first': 1, 'last': 1000},
          {'authority': 'lane-b', 'first': 1001, 'last': 2000}]


class ReceiverTest(unittest.TestCase):
    def local(self, path):
        return self.root / path.lstrip('/')

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.multiple(recover, WORK=self.root / 'registry',
                                         RUNTIME=self.root / 'runtime', Path=self.local))
        self.issuer = self.enterContext(patch('recover.subprocess.run', side_effect=self.issue))
        self.fault = None
        recover.RUNTIME.mkdir(mode=0o700)
        for name in ['ca.pem', 'pgpass']:
            (recover.RUNTIME / name).touch(mode=0o600)
        self.instance = self.local('/sys/class/dmi/id/board_asset_tag')
        self.instance.parent.mkdir(parents=True)
        self.instance.write_text('i-' + 'a' * 17)
        self.local('/nix/store').mkdir(parents=True)
        profiles, self.runs = {}, {}

        def target(db):
            return {'service': db, 'serviceFile': str(recover.RUNTIME / 'pg.conf')}

        for lane, epoch, run_id in [('a', '21', 1), ('b', '23', 1001)]:
            handle = {'triggerId': f'v2-{WIRE}-canary-{lane}-{NONCE}', 'epoch': epoch, 'runId': run_id, 'force': True}
            self.runs[lane] = dict(handle, path=f"/nix/store/{lane * 32}-hydra-fleet-{lane}")
            queue = {'wireHistory': WIRE, 'scope': 'f' * 64,
                     'destination': {'registry': target('managed'), 'ledger': target('managed')},
                     'evaluator': {'registry': target('source_' + lane), 'ledger': target('ledger_' + lane),
                                   'invocationRange': {'owner': 'lane-' + lane, 'ranges': RANGES}}}
            profiles[lane] = {'project': 'demo', 'jobset': lane, 'groupedManaged': True, 'managedWarmQueue': queue,
                              'directory': str(recover.WORK / lane), 'receiver': 'ec2-canary-receiver',
                              'trustedPublicKey': KEY, 'privateS3Cache': {'bucket': 'example', 'region': 'us-west-2'}}
        self.write('canary', {'wireHistory': WIRE, 'nonce': NONCE})
        self.save_runs(self.runs)
        self.plan = dict(profiles=profiles, writer='writer.invalid', instanceId=self.instance.read_text())
        self.write('profiles', self.plan)

    def write(self, name, data):
        (self.root / f'{name}.json').write_text(json.dumps(data))

    def save_runs(self, runs):
        for lane, run in runs.items():
            self.write(f'canary-{lane}', {k: v for k, v in run.items() if k != 'path'})
        self.write('canary-complete', {'wireHistory': WIRE, 'runs': runs})

    def issue(self, cmd, **options):
        self.assertEqual(cmd[:2], ['hydra-managed-warm-issuer-postgres', '--recover-published-from-cache'])
        profile = recover.read(Path(cmd[2]))
        lane, step = divmod(self.issuer.call_count - 1, 4)
        lane = 'ab'[lane]
        run = self.runs[lane]
        self.assertEqual((profile['jobset'], cmd[3]), (lane, run['triggerId']))
        path = self.local(run['path'])
        self.assertEqual(path.exists(), step >= 2)
        fault = self.fault
        if step in (0, 2):
            self.assertEqual(profile['trustedPublicKey'], 'artifacts-1:' + recover.OTHER_KEY)
            failure = f"path '{run['path']}' is untrusted"
            if fault == 'denied':
                failure = 'no cache access'
            if fault == 'import':
                path.write_text('a\n')
            if step == 2 and fault == 'removed':
                path.unlink()
            if step == 2 and fault == 'accepted':
                return CompletedProcess(cmd, 0, '"skipped"', failure)
            noise = {'noisy-rejection': 'skipped\n', 'ambiguous': '{"status":"confirmed"}'}
            return CompletedProcess(cmd, 1, noise.get(fault, ''), failure)
        self.assertEqual(profile['trustedPublicKey'], KEY)
        if step == 1:
            path.write_text('bad\n' if fault == 'content' else lane + '\n')
        # Realization allocation is independent of the parent invocation. Even
        # when requests collide, the assignments and full keys still differ.
        request = {'a': 2**64 - 1, 'b': 2**63}[lane]
        request = {'duplicate': 2**63, 'low': 2**63 - 1, 'high': 2**64}.get(fault, request)
        generation = int(fault == 'generation')
        assignment = '1' * 64 if fault == 'long-key' else int(lane == 'b')
        ref = {'identity': lane * 64, 'directory': profile['directory'], 'destination': profile['receiver'],
               'key': f'published-{WIRE}-{request}-{generation}-{assignment}'}
        if fault == 'foreign':
            ref['directory'] = '/other'
        if fault == 'nested-error':
            ref['error'] = 'failed'
        report = {'status': 'confirmed' if step == 1 else 'skipped', 'path': run['path'], 'reference': json.dumps(ref),
                  'closureSha256': 'd' * 64, 'narHash': 'sha256-' + 'A' * 43 + '=', 'narSize': 1}
        if step == 1 and fault in ('skipped', 'failed'):
            report['status'] = fault
        if fault == 'path':
            report['path'] = self.runs['b']['path']
        if fault == 'extra':
            report['error'] = 'failed'
        if step == 3:
            replay = {'changed': {'narSize': True}, 'reconfirmed': {'status': 'confirmed'},
                      'extra-replay': {'error': 'failed'}}
            report.update(replay.get(fault, {}))
        if fault == 'duplicate-reference':
            report['reference'] = '{"key":"other",' + report['reference'][1:]
        stdout = json.dumps(report) + '\n'
        if fault == 'mixed' and step == 1:
            stdout = 'skipped\n' + stdout
        if fault == 'kubectl':
            stdout += 'pod deleted\n'
        if fault == 'double':
            stdout *= 2
        if fault == 'duplicate-field':
            stdout = '{"status":"skipped",' + stdout[1:]
        if fault == 'warm-chatter' and step == 3:
            stdout += 'confirmed\n'
        if fault == 'transport':
            return CompletedProcess(cmd, 1, stdout, 'failed')
        return CompletedProcess(cmd, 0, stdout, '')

    def test_pair(self):
        result = recover.recover(self.root)
        self.assertEqual(self.issuer.call_count, 8)
        for lane in 'ab':
            evidence = result['recovery'][lane]
            self.assertEqual(evidence['receipt']['path'], self.runs[lane]['path'])
            self.assertEqual(evidence['replay'], evidence['receipt'] | {'status': 'skipped'})
            self.assertEqual(evidence['coldRejection'], evidence['retainedRejection'])
        config = (recover.RUNTIME / 'pg.conf').read_text()
        self.assertEqual(config.count('user=hydra_receiver\n'), 5)
        self.assertEqual(config.count('sslmode=verify-full\n'), 5)
        self.assertNotIn('journal_', config)

    def refuse(self, message, exception=AssertionError):
        self.assertRaisesRegex(exception, message, recover.recover, self.root)
        self.issuer.assert_not_called()
        self.assertFalse(recover.WORK.exists())

    def test_refuse_before_first_import(self):
        self.instance.write_text('i-' + 'c' * 17)
        self.refuse('wrong EC2 instance')
        self.instance.write_text('i-' + 'a' * 17)
        key = recover.RUNTIME / 'signing'
        key.touch()
        self.refuse('private receiver inputs')
        key.unlink()
        path = self.local(self.runs['b']['path'])
        path.write_text('b\n')
        self.refuse('fresh receiver', ValueError)
        path.unlink()
        path.symlink_to('missing')
        self.refuse('fresh receiver', ValueError)
        path.unlink()
        recover.WORK.mkdir()
        self.assertRaises(FileExistsError, recover.recover, self.root)
        self.issuer.assert_not_called()
        recover.WORK.rmdir()
        for change in [{'epoch': '22'}, {'triggerId': 'other'}, {'runId': 1001.0}, {'path': self.runs['a']['path']}]:
            runs = self.runs | {'b': self.runs['b'] | change}
            self.write('canary-complete', {'wireHistory': WIRE, 'runs': runs})
            self.refuse('historical handle')

    def test_saved_handle_limits(self):
        runs = {'a': self.runs['a'] | {'epoch': '20', 'runId': 1000},
                'b': self.runs['b'] | {'epoch': '2' + str(2**128 - 1), 'runId': 2000}}
        self.save_runs(runs)
        self.assertEqual(recover.check_inputs(self.root)[1]['runs'], runs)

    def test_matching_but_invalid_handles(self):
        # A matching copy in canary-complete is not an independent witness.
        for lane, field, values in [
            ('a', 'epoch', [21, '0', '11', '2', '200', '2\u0661', '2' + str(2**128), '2' * 41]),
            ('a', 'runId', [0, True, 1.0, '1', 1001]),
            ('b', 'runId', [2, 1000, 2001, 2**64]),
        ]:
            for value in values:
                with self.subTest(lane=lane, field=field, value=value):
                    self.save_runs(self.runs | {lane: self.runs[lane] | {field: value}})
                    self.refuse('historical handle')

    def test_foreign_allocation(self):
        evaluator = self.plan['profiles']['b']['managedWarmQueue']['evaluator']
        for allocation in [{'owner': 'lane-a', 'ranges': RANGES},
                           {'owner': 'lane-b', 'ranges': [RANGES[0], RANGES[1] | {'last': 2001}]},
                           {'owner': 'lane-b', 'ranges': [RANGES[0] | {'first': True}, RANGES[1]]}]:
            with self.subTest(allocation=allocation), patch.dict(evaluator, invocationRange=allocation):
                self.write('profiles', self.plan)
                self.refuse('invocation range')

    def test_duplicate_publication(self):
        self.fault = 'duplicate'
        self.assertRaisesRegex(AssertionError, 'duplicate published request', recover.recover, self.root)

    def test_foreign_profile(self):
        queue = self.plan['profiles']['b']['managedWarmQueue']
        for fields, error in [({'wireHistory': 'd' * 64}, 'foreign profile'),
                              ({'scope': 'd' * 64}, 'foreign profile'),
                              ({'evaluator': {'registry': {}, 'ledger': {}}}, 'unexpected database target')]:
            with self.subTest(fields=fields), patch.dict(queue, fields):
                self.write('profiles', self.plan)
                self.refuse(error)

    def test_negative_controls(self):
        recover.WORK.mkdir(mode=0o700)
        profile = self.plan['profiles']['a']
        run = self.runs['a']
        errors = {
            'signature rejection': ('denied', 'accepted', 'noisy-rejection', 'ambiguous'),
            'fresh receiver': ('import',),
            'wrong local demo': ('content', 'removed'),
            'wrong recovery registry': ('foreign',),
            'wrong recovered': ('path', 'generation'),
            'issuer failed': ('transport',),
            'invalid published key': ('low', 'high', 'long-key'),
            'Expecting value': ('mixed',),
            'Extra data': ('double', 'warm-chatter', 'kubectl'),
            'unconfirmed': ('skipped', 'failed'),
            'unexpected issuer result': ('extra',),
            'invalid retention reference': ('nested-error',),
            'duplicate JSON field': ('duplicate-field', 'duplicate-reference'),
            'changed retained': ('extra-replay', 'reconfirmed', 'changed'),
        }
        for error, faults in errors.items():
            for fault in faults:
                with self.subTest(fault=fault):
                    self.fault = fault
                    self.issuer.reset_mock()
                    try:
                        self.assertRaisesRegex((AssertionError, ValueError), error, recover.recover_lane, profile, run)
                    finally:
                        (recover.WORK / 'a').rmdir()
                        self.local(run['path']).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
