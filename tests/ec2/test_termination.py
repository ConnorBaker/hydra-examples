"""No network calls: botocore validates both the operation and its arguments."""
import copy
import io
import json
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from botocore.exceptions import ClientError
from botocore.session import get_session
from botocore.stub import Stubber

from termination import check_binding, main, observe, unique_object


class TestPreflight(unittest.TestCase):
    def setUp(self):
        actor = 'a' * 32
        self.binding = dict(account='123456789012', region='us-east-2', instanceId='i-0123456789abcdef0',
                            claimant='20', invocation=actor)
        member = dict(claimant='20', host='worker2', port=20070, directoryMatches=True, directoryRevision=1,
                      admitted=actor, live=actor, directoryWorker=actor, routeReachable=True,
                      held=False, action='keepServing')
        self.binding['admission'] = dict(status='ok', mode='inspect', epoch=1, pool='pool', scope='scope',
                                         history='h1', wireHistory='w1', members=[member])
        self.now = copy.deepcopy(self.binding['admission'])
        self.now['epoch'] += 1  # Controller takeover must not invalidate a worker.
        self.now['members'][0].update(held=True, action='keepHeld', routeReachable=False, live=None)
        instance = dict(InstanceId=self.binding['instanceId'], State=dict(Name='terminated', Code=48))
        self.response = dict(Reservations=[dict(OwnerId=self.binding['account'], Instances=[instance])],
                             ResponseMetadata=dict(HTTPStatusCode=200, RequestId='request-1'))
        self.ec2 = get_session().create_client('ec2', region_name=self.binding['region'],
                                               aws_access_key_id='fixture', aws_secret_access_key='fixture')
        self.params = dict(InstanceIds=[self.binding['instanceId']])
        self.addCleanup(self.ec2.close)

    def probe(self, response):
        check_binding(self.binding, self.now)
        with Stubber(self.ec2) as stub:
            stub.add_response('describe_instances', response, self.params)
            return observe(self.ec2, self.binding)

    def test_exclusive_route_when_charged(self):
        other = dict(claimant='19', host='worker1', admitted='b' * 32,
                     directoryWorker='b' * 32, directoryMatches=True)
        self.binding['admission']['members'].append(other)
        with self.assertRaisesRegex(ValueError, 'changed claimant roster'):
            check_binding(self.binding, self.now)
        self.now['members'].append(other.copy())
        check_binding(self.binding, self.now)
        for key in ('live', 'directoryWorker', 'admitted', 'host'):
            now = copy.deepcopy(self.now)
            now['members'][1][key] = 'worker2' if key == 'host' else self.binding['invocation']
            with self.assertRaisesRegex(ValueError, 'shared between claimants'):
                check_binding(self.binding, now)

        for which in (self.binding['admission'], self.now):
            with patch.dict(which['members'][1], directoryMatches=False):
                with self.assertRaisesRegex(ValueError, 'peer directory route'):
                    check_binding(self.binding, self.now)

    def test_exact_instance(self):
        result = self.probe(self.response)
        self.assertEqual(result, {k: v for k, v in self.binding.items() if k != 'admission'} |
                         dict(state='terminated', requestId='request-1'))

    def test_identity(self):
        old = self.binding['admission']
        for attr in ('pool', 'history', 'scope', 'wireHistory'):
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                check_binding(self.binding, self.now | {attr: 'other'})
        for attr, value in [('admitted', 'b' * 32), ('directoryWorker', 'b' * 32), ('host', 'other'),
                            ('port', 1234), ('directoryRevision', 2), ('directoryMatches', False),
                            ('live', 'b' * 32), ('routeReachable', True), ('held', False),
                            ('action', 'keepServing'), ('claimant', '19')]:
            changed = self.now['members'][0] | {attr: value}
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                check_binding(self.binding, self.now | {'members': [changed]})
        for report in (self.now | {'mode': 'reconcile'}, self.now | {'members': []},
                       self.now | {'members': self.now['members'] * 2}):
            with self.assertRaises(ValueError):
                check_binding(self.binding, report)
        with self.assertRaises(ValueError):
            check_binding(self.binding | {'admission': self.now}, self.now)
        with self.assertRaises(ValueError):
            check_binding(self.binding, old)
        with self.assertRaises(ValueError):
            json.loads('{"instanceId":"one", "instanceId":"two"}', object_pairs_hook=unique_object)

    def test_cli_provider_response(self):
        # Use the actual SDK client object. A mock creation return value
        # would invent context-manager methods absent in this release.
        with tempfile.TemporaryDirectory() as root, Stubber(self.ec2) as stub:
            path = Path(root) / 'binding.json'
            path.write_text(json.dumps(self.binding))
            stub.add_response('describe_instances', self.response, self.params)
            with (patch('termination.get_session') as session,
                  patch.object(sys, 'argv', ['preflight', str(path)]),
                  patch.object(sys, 'stdin', io.StringIO(json.dumps(self.now))),
                  patch.object(sys, 'stdout', io.StringIO()) as stdout,
                  patch.object(self.ec2, 'close', wraps=self.ec2.close) as close):
                session.return_value.create_client.return_value = self.ec2
                main()
                close.assert_called_once()
            stub.assert_no_pending_responses()
            result = json.loads(stdout.getvalue())
            self.assertEqual(result, {k: v for k, v in self.binding.items() if k != 'admission'} |
                             dict(state='terminated', requestId='request-1'))

    def test_vm_provider_stub_both_observations(self):
        script = os.environ.get('SIMULATE_FILE') or Path(__file__).parents[1] / 'systemd-fleet/provider.py'
        for state in ('running', 'terminated'):
            observation = dict(binding=self.binding, inspection=self.now, instance=self.binding['instanceId'], state=state)
            with (self.subTest(state=state), patch.object(sys, 'stdin', io.StringIO(json.dumps(observation))),
                  patch.object(sys, 'stdout', io.StringIO()) as stdout):
                runpy.run_path(str(script), run_name='__main__')
                if state == 'running':
                    self.assertEqual(stdout.getvalue().strip(), 'running: termination refused')
                else:
                    self.assertEqual(json.loads(stdout.getvalue()),
                                     {k: v for k, v in self.binding.items() if k != 'admission'} |
                                     dict(state='terminated', requestId='qemu-stub'))

    def test_cli_rejects_before_provider_call(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'binding.json'
            path.write_text(json.dumps(self.binding))
            for report in ('{}', '{"members": [], "members": []}', json.dumps(self.binding['admission'])):
                with self.subTest(report=report), patch('termination.get_session') as session, \
                        patch.object(sys, 'argv', ['preflight', str(path)]), \
                        patch.object(sys, 'stdin', io.StringIO(report)), \
                        patch.object(sys, 'stderr', io.StringIO()) as stderr, \
                        patch.object(sys, 'stdout', io.StringIO()) as stdout, self.assertRaises(SystemExit) as rc:
                    main()
                self.assertEqual(rc.exception.code, 1)
                self.assertEqual(stdout.getvalue(), '')
                self.assertNotIn(self.binding['invocation'], stderr.getvalue())
                session.assert_not_called()

    def test_nonterminal_and_inconsistent_states(self):
        for name, code in [('pending', 0), ('running', 16), ('shutting-down', 32), ('stopping', 64),
                           ('stopped', 80), ('terminated', 16), ('running', 48)]:
            self.response['Reservations'][0]['Instances'][0]['State'] = dict(Name=name, Code=code)
            with self.subTest(name=name, code=code), self.assertRaises(ValueError):
                self.probe(self.response)

    def test_wrong_instance_or_account(self):
        reservation = self.response['Reservations'][0]
        instances = reservation['Instances']
        wrong = instances[0] | {'InstanceId': 'i-fffffffffffffffff'}
        for rs in ([], [reservation, reservation], [reservation | {'OwnerId': '000000000000'}],
                   [reservation | {'Instances': []}], [reservation | {'Instances': instances * 2}],
                   [reservation | {'Instances': [wrong]}]):
            with self.subTest(reservations=rs), self.assertRaises(ValueError):
                self.probe(self.response | {'Reservations': rs})
        with self.assertRaises(ValueError):
            self.probe(self.response | {'NextToken': 'more'})
        with self.assertRaises(ValueError):
            observe(self.ec2, self.binding | {'region': 'us-west-2'})

    def test_not_found_is_not_terminated(self):
        for code in ('InvalidInstanceID.NotFound', 'UnauthorizedOperation', 'RequestLimitExceeded'):
            with self.subTest(code=code), Stubber(self.ec2) as stub:
                stub.add_client_error('describe_instances', service_error_code=code, expected_params=self.params)
                with self.assertRaises(ClientError):
                    observe(self.ec2, self.binding)
