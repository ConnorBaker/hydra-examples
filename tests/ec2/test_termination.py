"""No network calls: botocore validates both the operation and its arguments.

Synthetic replies do not prove VM exit or authorize a replan. Exercise the
read-only preflight itself, not a second command that interprets the result.
"""
import io
import json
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
        identity = dict(account='123456789012', region='us-east-2', instanceId='i-0123456789abcdef0',
                        claimant='20', invocation=actor)
        member = dict(claimant='20', host='worker2', port=20070, directoryMatches=True, directoryRevision=1,
                      admitted=actor, live=actor, directoryWorker=actor, routeReachable=True,
                      held=False, action='keepServing')
        admission = dict(status='ok', mode='inspect', epoch=1, pool='pool', scope='scope',
                         history='h1', wireHistory='w1', members=[member])
        self.binding = dict(identity, admission=admission)
        self.expected = dict(identity, state='terminated', requestId='request-1')
        # Controller takeover must not invalidate a worker.
        held = dict(member, held=True, action='keepHeld', routeReachable=False, live=None)
        self.now = dict(admission, epoch=2, members=[held])
        instance = dict(InstanceId=self.binding['instanceId'], State=dict(Name='terminated', Code=48))
        self.response = dict(Reservations=[dict(OwnerId='123456789012', Instances=[instance])],
                             ResponseMetadata=dict(HTTPStatusCode=200, RequestId='request-1'))
        self.ec2 = get_session().create_client('ec2', region_name='us-east-2',
                                               aws_access_key_id='fixture', aws_secret_access_key='fixture')
        self.params = dict(InstanceIds=[self.binding['instanceId']])
        self.addCleanup(self.ec2.close)
        self.stub = self.enterContext(Stubber(self.ec2))
        self.addCleanup(self.stub.assert_no_pending_responses)

    def probe(self, response):
        check_binding(self.binding, self.now)
        self.stub.add_response('describe_instances', response, self.params)
        return observe(self.ec2, self.binding)

    def test_exclusive_route_when_charged(self):
        other = dict(claimant='19', host='worker1', admitted='b' * 32,
                     directoryWorker='b' * 32, directoryMatches=True)
        self.binding['admission']['members'].append(other)
        self.assertRaisesRegex(ValueError, 'changed claimant roster', check_binding, self.binding, self.now)
        peer = other.copy()
        self.now['members'].append(peer)
        check_binding(self.binding, self.now)
        for key in ('live', 'directoryWorker', 'admitted', 'host'):
            value = 'worker2' if key == 'host' else self.binding['invocation']
            with self.subTest(key=key), patch.dict(peer, {key: value}):
                self.assertRaisesRegex(ValueError, 'shared between claimants', check_binding, self.binding, self.now)
        for member in (other, peer):
            with patch.dict(member, directoryMatches=False):
                self.assertRaisesRegex(ValueError, 'peer directory route', check_binding, self.binding, self.now)

    def test_exact_instance(self):
        self.assertEqual(self.probe(self.response), self.expected)

    def test_identity(self):
        for attr in ('pool', 'history', 'scope', 'wireHistory'):
            with self.subTest(attr=attr):
                self.assertRaises(ValueError, check_binding, self.binding, self.now | {attr: 'other'})
        for attr, value in [('admitted', 'b' * 32), ('directoryWorker', 'b' * 32), ('host', 'other'),
                            ('port', 1234), ('directoryRevision', 2), ('directoryMatches', False),
                            ('live', 'b' * 32), ('routeReachable', True), ('held', False),
                            ('action', 'keepServing'), ('claimant', '19')]:
            with self.subTest(attr=attr), patch.dict(self.now['members'][0], {attr: value}):
                self.assertRaises(ValueError, check_binding, self.binding, self.now)
        for report in (self.now | {'mode': 'reconcile'}, self.now | {'members': []},
                       self.now | {'members': self.now['members'] * 2}, self.binding['admission']):
            self.assertRaises(ValueError, check_binding, self.binding, report)
        self.assertRaises(ValueError, check_binding, self.binding | {'admission': self.now}, self.now)
        with self.assertRaises(ValueError):
            json.loads('{"instanceId":"one", "instanceId":"two"}', object_pairs_hook=unique_object)

    def prepare_cli(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'binding.json'
        path.write_text(json.dumps(self.binding))
        self.enterContext(patch.object(sys, 'argv', ['preflight', str(path)]))
        # Use the actual SDK client object. A mock creation return value
        # would invent context-manager methods absent in this release.
        session = self.enterContext(patch('termination.get_session'))
        session.return_value.create_client.return_value = self.ec2
        return session

    def test_cli_provider_response(self):
        session = self.prepare_cli()
        self.response['ResponseMetadata']['RequestId'] = 'request-cli'
        self.stub.add_response('describe_instances', self.response, self.params)
        with (patch.multiple(sys, stdin=io.StringIO(json.dumps(self.now)), stdout=io.StringIO()),
              patch.object(self.ec2, 'close', wraps=self.ec2.close) as close):
            main()
            close.assert_called_once()
            self.assertEqual(json.loads(sys.stdout.getvalue()), dict(self.expected, requestId='request-cli'))
        options = session.return_value.create_client.call_args.kwargs
        self.assertEqual(options['region_name'], 'us-east-2')
        self.assertTrue(options['config'].ignore_configured_endpoint_urls)

    def assert_refused(self, report):
        with patch.multiple(sys, stdin=io.StringIO(report), stdout=io.StringIO(), stderr=io.StringIO()):
            with self.assertRaises(SystemExit) as rc:
                main()
            self.assertEqual(rc.exception.code, 1)
            self.assertEqual(sys.stdout.getvalue(), '')
            self.assertNotIn(self.binding['invocation'], sys.stderr.getvalue())
            return sys.stderr.getvalue()

    def test_cli_rejects_running_instance(self):
        self.prepare_cli()
        self.response['Reservations'][0]['Instances'][0]['State'] = dict(Name='running', Code=16)
        self.stub.add_response('describe_instances', self.response, self.params)
        error = self.assert_refused(json.dumps(self.now))
        self.assertEqual(error, 'Termination unconfirmed: EC2 termination not confirmed\n')

    def test_cli_rejects_before_provider_call(self):
        session = self.prepare_cli()
        for report in ('{}', '{"members": [], "members": []}', json.dumps(self.binding['admission'])):
            with self.subTest(report=report):
                self.assert_refused(report)
                session.assert_not_called()

    def test_nonterminal_and_inconsistent_states(self):
        for name, code in [('pending', 0), ('running', 16), ('shutting-down', 32), ('stopping', 64),
                           ('stopped', 80), ('terminated', 16), ('running', 48)]:
            self.response['Reservations'][0]['Instances'][0]['State'] = dict(Name=name, Code=code)
            with self.subTest(name=name, code=code), self.assertRaisesRegex(ValueError, 'EC2 termination not confirmed'):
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
        self.assertRaises(ValueError, self.probe, self.response | {'NextToken': 'more'})
        self.assertRaises(ValueError, observe, self.ec2, self.binding | {'region': 'us-west-2'})

    def test_not_found_is_not_terminated(self):
        for code in ('InvalidInstanceID.NotFound', 'UnauthorizedOperation', 'RequestLimitExceeded'):
            with self.subTest(code=code):
                self.stub.add_client_error('describe_instances', service_error_code=code, expected_params=self.params)
                self.assertRaises(ClientError, observe, self.ec2, self.binding)
