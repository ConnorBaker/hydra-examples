"""Offline contracts for VM admission evidence."""
from itertools import permutations
import unittest

from host_identity import capture, check_binding


class Admission(unittest.TestCase):
    def test_capture_before_loss(self):
        actor, other = 'a' * 32, 'b' * 32
        inventory = dict(region='us-east-2', hosts={'w': dict(role='worker', slot='one', instance_id='i-' + '1' * 17)},
                         endpoints=dict(workers={'one': dict(host='w', port=20070)}))
        identity = dict(scope='s', pool='p', history='h', wireHistory='w')
        model = dict(identity, claimant='19', claimants=['19'], port=20070)
        member = dict(claimant='19', host='w', port=20070, directoryRevision=1, directoryWorker=actor,
                      admitted=actor, live=actor, held=False, action='keepServing', routeReachable=True,
                      directoryMatches=True, directoryDraining=False, drainRequested=False)
        report = dict(identity, mode='inspect', status='ok', epoch=1, members=[member])
        args = inventory, 'w', model, '123456789012', actor
        binding = capture(*args, report)
        for change in [dict(admitted=None), dict(live=None), dict(routeReachable=False), dict(action='advertise'),
                       dict(admitted=other, directoryWorker=other, live=other)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                capture(*args, dict(report, members=[member | change]))

        # A named VM can be deleted and recreated. Capture the immutable ID,
        # but never allow this proof into the EC2-only termination checker.
        azure = '11111111-2222-3333-4444-555555555555'
        for provider, account, region, zone, instance in [('gcp', 'test-project', 'us-east1', 'us-east1-a', '9123'),
                                                           ('azure', azure, 'eastus2', '1', azure)]:
            node = dict(inventory['hosts']['w'], instance_id=instance, resource='vm', az=zone,
                        ip='10.11.0.33', root_volume='disk')
            other_cloud = dict(inventory, provider=provider, account=account, region=region, image='image', hosts={'w': node})
            proof = capture(other_cloud, 'w', model, account, actor, report)
            self.assertEqual(proof, dict(binding, provider=provider, account=account, region=region, zone=zone,
                                         ip=node['ip'], instanceId=instance, resource='vm', root_volume='disk', image='image'))
            with self.assertRaisesRegex(ValueError, 'EC2 evidence only'):
                check_binding(proof, report)
            node.update(instance_id=binding['instanceId'])
            with self.assertRaisesRegex(ValueError, 'invalid instanceId'):
                capture(other_cloud, 'w', model, account, actor, report)

        # Drain and takeover neither prove loss nor invalidate an existing charge.
        # A positive binding cannot be reconstructed from the later held report.
        for order in permutations(('drain', 'disconnect', 'takeover')):
            held = dict(member, held=True, action='keepHeld')
            current = dict(report, members=[held])
            for event in order:
                if event == 'disconnect':
                    held.update(live=None, routeReachable=False)
                elif event == 'drain':
                    held.update(drainRequested=True)
                else:
                    current.update(epoch=2)
                with self.subTest(order=order, event=event):
                    with self.assertRaises(ValueError):
                        capture(*args, current)
                    if held['live'] is None:
                        check_binding(binding, current)
                    else:
                        with self.assertRaisesRegex(ValueError, 'route still live'):
                            check_binding(binding, current)
