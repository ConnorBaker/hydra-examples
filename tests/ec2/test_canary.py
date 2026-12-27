"""Exercise the provisioner-to-receiver file handoff with a simulated transport."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

import distributed as d
import recover


class Canary(unittest.TestCase):
    def test_canary_crash_after_acceptance(self):
        self.exercise('b' * 64)

    def exercise(self, wire, profile=None):
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        io = Mock(state=state, control='ctl')
        io.checked.return_value = dict(wireHistory=wire)
        io.operator.controls = ['ctl', 'peer']
        io.admissions.return_value = dict(wireHistory=wire)
        submissions = {}
        reads = set()
        epoch = '29999'

        def run(controller, cmd, payload):
            self.assertIn('127.0.0.1:8082/api/v1/jobsets/demo/', cmd)
            lane, path = cmd.split('/demo/')[1].split('/', 1)
            rid = 1 if lane == 'a' else 1001
            if payload:
                self.assertIn(path, ('trigger', 'trigger/lookup'))
                self.assertTrue(payload['force'])
                self.assertTrue(payload['triggerId'].startswith(f'v2-{wire}-canary-{lane}-'))
                replay = lane in submissions
                self.assertEqual(submissions.setdefault(lane, payload.copy()), payload)
                if not replay and lane == 'a':
                    raise TimeoutError()
                if path == 'trigger/lookup':
                    self.assertTrue(replay)
                data = dict(accepted=True, durable=True, replayed=replay, runId=rid, epoch=epoch)
                return json.dumps(data) + ('\n202' if path == 'trigger' else '\n200')
            body = dict(project='demo', name=lane)
            self.assertEqual(path, f'runs/{epoch}/{rid}')
            reads.add((controller, lane))
            selection = dict(name=['ci', 'job'], output='out')
            build = dict(status='succeeded', selection=selection, reportedPath='/nix/store/' + '0'*32 + '-hydra-fleet-' + lane)
            item = dict(id=rid, evaluation=dict(status='succeeded'), status='succeeded', builds=[build])
            return json.dumps(dict(body, epoch=epoch, run=item, selections=[selection])) + "\n200"

        io.run.side_effect = run
        with self.assertRaises(TimeoutError):
            d.canary(io)
        result = d.canary(io)
        self.assertEqual(result, d.canary(io))
        self.assertEqual(reads, {(ctl, lane) for lane in 'ab' for ctl in ['ctl', 'peer']})
        self.assertEqual(set(submissions), set('ab'))
        if profile is not None:
            # These are the files the real operator just wrote. No root or issuer.
            (state / 'profiles.json').write_text(json.dumps(profile))
            self.assertEqual(recover.check_inputs(state), (profile, result))
        epoch = '210000'
        with self.assertRaisesRegex(SystemExit, 'changed canary identity'):
            d.canary(io)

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
