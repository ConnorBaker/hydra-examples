"""Only synthetic files and a scripted issuer; no Nix, AWS, PostgreSQL or root."""
from functools import partial
import json
from subprocess import CompletedProcess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import recover
import runner

WIRE = 'a' * 64
NONCE = 'b' * 20
KEY = 'artifacts-1:' + 'A' * 43 + '='
SITE = dict(version=1, project='catalog', selection=dict(name=['release', 'artifact'], output='out'),
            jobs={'a': dict(label='manual', name='catalog-manual', cpu=2),
                  'b': dict(label='index', name='catalog-index', cpu=3)},
            inputs={k: f'/nix/store/{k * 32}-site-{k}.nix' for k in 'ab'},
            directory=f"/nix/store/{'0' * 32}-hydra-fleet-jobs")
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
        self.requests = {'a': 2**64 - 1, 'b': 2**63}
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
                     'rule': dict(profile='lane-' + lane, name=['ci', 'job'], output='out'),
                     'destination': {'registry': target('managed'), 'ledger': target('managed')},
                     'evaluator': {'registry': target('source_' + lane), 'ledger': target('ledger_' + lane),
                                   'resourceLimits': [dict(name='cpu', maximum=4)],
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

    def receipt(self, profile, status='confirmed'):
        # Realization allocation is independent of the parent invocation. Even
        # when requests collide, the assignments and full keys still differ.
        lane = profile['jobset']
        ref = dict(identity=lane * 64, directory=profile['directory'], destination=profile['receiver'],
                   key=f'published-{WIRE}-{self.requests[lane]}-0-{int(lane == "b")}')
        return dict(status=status, path=self.runs[lane]['path'], reference=json.dumps(ref),
                    closureSha256='d' * 64, narHash='sha256-' + 'A' * 43 + '=', narSize=1)

    def issue(self, cmd, *, fault=None, first=None, replay=None, **options):
        self.assertEqual(cmd[:2], ['hydra-managed-warm-issuer-postgres', '--recover-published-from-cache'])
        profile = recover.read(Path(cmd[2]))
        lane, step = divmod(self.issuer.call_count - 1, 4)
        lane = 'ab'[lane]
        run = self.runs[lane]
        self.assertEqual((profile['jobset'], cmd[3]), (lane, run['triggerId']))
        path = self.local(run['path'])
        self.assertEqual(path.exists(), step >= 2)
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
        stdout = first if step == 1 else replay
        if stdout is None:
            receipt = self.receipt(profile, 'confirmed' if step == 1 else 'skipped')
            stdout = json.dumps(receipt) + '\n'
        if fault == 'transport':
            return CompletedProcess(cmd, 1, stdout, 'failed')
        return CompletedProcess(cmd, 0, stdout, '')

    def custom(self):
        self.enterContext(patch.multiple(runner, PROJECT='catalog', WORKLOAD=SITE, SELECTION=SITE['selection']))
        self.plan['workload'] = SITE
        for lane, profile in self.plan['profiles'].items():
            job = SITE['jobs'][lane]
            profile['project'] = SITE['project']
            q = profile['managedWarmQueue']
            q['rule'] = dict(SITE['selection'], profile='lane-' + lane)
            q['evaluator']['resourceLimits'] = [dict(name='cpu', maximum=job['cpu'])]
            self.runs[lane]['path'] = f"/nix/store/{lane * 32}-{job['name']}"
        self.save_runs(self.runs)
        self.write('profiles', self.plan)

    def test_workload_before_prepare(self):
        for key in (None, 'invalid', 'name:' + recover.OTHER_KEY):
            for profile in self.plan['profiles'].values():
                profile['trustedPublicKey'] = key
            self.write('profiles', self.plan)
            self.refuse('public key')
        for profile in self.plan['profiles'].values():
            profile['trustedPublicKey'] = KEY
        for change in (dict(workload=None), dict(workload=SITE), dict(site=SITE)):
            self.write('profiles', self.plan | change)
            self.refuse('workload')
        q = self.plan['profiles']['b']['managedWarmQueue']
        for field, change in [(q['rule'], dict(name=['release', 'artifact'])),
                              (q['rule'], dict(profile='lane-a')),
                              (q['evaluator']['resourceLimits'][0], dict(maximum=3))]:
            with patch.dict(field, change):
                self.write('profiles', self.plan)
                self.refuse('workload')
        self.custom()
        plain = dict(self.plan)
        del plain['workload']
        self.write('profiles', plain)
        self.refuse('workload')
        b = self.plan['profiles']['b']
        q = b['managedWarmQueue']
        for target, change, error in [
            (self.plan, dict(workload=SITE | dict(version=True)), 'workload'),
            (self.plan, dict(workload=SITE | dict(inputs={})), 'workload'),
            (b, dict(project='demo'), 'foreign profile'),
            (b, dict(trustedPublicKey='other:' + 'A' * 43 + '='), 'foreign profile'),
            (q['rule'], dict(name=['ci', 'job']), 'selection'),
            (q['rule'], dict(profile='lane-a'), 'profile'),
            (q['evaluator']['resourceLimits'][0], dict(maximum=3.0), 'CPU'),
        ]:
            with self.subTest(change=change), patch.dict(target, change):
                self.write('profiles', self.plan)
                self.refuse(error)
        self.write('profiles', self.plan)
        self.runs['b']['path'] += '-other'
        self.save_runs(self.runs)
        self.refuse('historical handle')

    def test_workload_nar_bytes(self):
        self.custom()
        hashes = []

        def run(cmd, **options):
            if cmd[0] != 'nix':
                return self.issuer(cmd, **options)
            path = Path(cmd[-1])
            self.assertEqual(cmd[:-1], ['nix', '--extra-experimental-features', 'nix-command',
                                       'hash', 'path', '--type', 'sha256'])
            self.assertTrue(path.is_file())
            hashes.append(path)
            return CompletedProcess(cmd, 0, 'sha256-' + 'A' * 43 + '=\n', '')

        with patch('recover.subprocess.run', side_effect=run):
            recover.recover(self.root)
        self.assertEqual(hashes, [self.local(self.runs[k]['path']) for k in 'aaabbb'])
        self.assertEqual(self.issuer.call_count, 8)

    def test_missing_or_changed_output(self):
        self.custom()
        profile = self.plan['profiles']['a']
        receipt = self.receipt(profile)
        path = self.local(receipt['path'])
        wrong = CompletedProcess([], 0, 'sha256-' + 'B' * 43 + '=', '')
        valid = CompletedProcess([], 0, receipt['narHash'], '')
        failed = CompletedProcess([], 1, receipt['narHash'], '')

        def issue(policy, run, *, reject=False):
            if not reject:
                if path.exists():
                    return receipt | dict(status='skipped')
                if present:
                    path.mkdir()
                return receipt

        recover.WORK.mkdir()
        with patch('recover.issue', side_effect=issue):
            for present, hashes, reason in [(False, [], 'missing recovered output'),
                                            (True, [wrong], 'different recovered NAR'),
                                            (True, [failed], 'different recovered NAR'),
                                            (True, [valid, valid, wrong], 'different recovered NAR')]:
                with self.subTest(hashes=hashes):
                    self.issuer.reset_mock()
                    self.issuer.side_effect = hashes
                    self.assertRaisesRegex(AssertionError, reason, recover.recover_lane, profile, self.runs['a'])
                    self.assertEqual(self.issuer.call_count, len(hashes))
                    (recover.WORK / 'a').rmdir()
                    if present:
                        path.rmdir()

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
        self.requests['a'] = self.requests['b']
        self.assertRaisesRegex(AssertionError, 'duplicate published request', recover.recover, self.root)

    def test_foreign_profile(self):
        queue = self.plan['profiles']['b']['managedWarmQueue']
        for fields, error in [({'wireHistory': 'd' * 64}, 'foreign profile'),
                              ({'scope': 'd' * 64}, 'foreign profile'),
                              ({'evaluator': queue['evaluator'] | {'registry': {}, 'ledger': {}}}, 'unexpected database target')]:
            with self.subTest(fields=fields), patch.dict(queue, fields):
                self.write('profiles', self.plan)
                self.refuse(error)

    def test_negative_controls(self):
        recover.WORK.mkdir(mode=0o700)
        profile = self.plan['profiles']['a']
        run = self.runs['a']

        def reject(error, fault=None, **output):
            with self.subTest(fault=fault, **output):
                self.issuer.reset_mock()
                self.issuer.side_effect = partial(self.issue, fault=fault, **output)
                try:
                    self.assertRaisesRegex((AssertionError, ValueError), error, recover.recover_lane, profile, run)
                finally:
                    (recover.WORK / 'a').rmdir()
                    self.local(run['path']).unlink(missing_ok=True)

        for fault in ('denied', 'accepted', 'noisy-rejection', 'ambiguous'):
            reject('signature rejection', fault)
        reject('fresh receiver', 'import')
        reject('wrong local demo', 'content')
        reject('wrong local demo', 'removed')
        reject('issuer failed', 'transport')

        first = self.receipt(profile)
        line = json.dumps(first) + '\n'
        reject('Expecting value', first='skipped\n' + line)
        reject('Extra data', first=line * 2)
        reject('Extra data', first=line + 'pod deleted\n')
        reject('duplicate JSON field', first='{"status":"skipped",' + line[1:])
        replay = self.receipt(profile, 'skipped')
        reject('Extra data', replay=json.dumps(replay) + '\nconfirmed\n')
        for change in [dict(error='failed'), dict(status='confirmed'), dict(narSize=True)]:
            reject('changed retained', replay=json.dumps(replay | change) + '\n')

        def changed(reason, **fields):
            reject(reason, first=json.dumps(first | fields) + '\n')

        def retention(reason, **fields):
            changed(reason, reference=json.dumps(json.loads(first['reference']) | fields))

        changed('unconfirmed', status='skipped')
        changed('unconfirmed', status='failed')
        changed('wrong recovered', path=self.runs['b']['path'])
        changed('unexpected issuer result', error='failed')
        changed('duplicate JSON field', reference='{"key":"other",' + first['reference'][1:])
        retention('wrong recovery registry', directory='/other')
        retention('invalid retention reference', error='failed')
        retention('wrong recovered', key=f'published-{WIRE}-{2**64 - 1}-1-0')
        for suffix in [f'{2**63 - 1}-0-0', f'{2**64}-0-0', f'{2**64 - 1}-0-' + '1' * 64]:
            retention('invalid published key', key=f'published-{WIRE}-{suffix}')


if __name__ == '__main__':
    unittest.main()
