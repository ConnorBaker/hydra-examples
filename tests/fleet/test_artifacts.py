"""A matching path and a well-formed digest don't identify a winning result."""
import hashlib
import json
import unittest
from types import SimpleNamespace

from artifacts import RecoveryBook


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        child = 2**63 + 1
        self.key = f'published-history-{child}-0-1'
        self.handle = dict(directory='/registry', destination='receiver', key=self.key, identity='b' * 64)
        self.receipt = dict(path='output', reference=json.dumps(self.handle), narHash='hash', narSize=8,
                            closureSha256='a' * 64, status='confirmed')
        self.book = RecoveryBook('history', 'receiver')
        self.route = dict(derivationPath='eval.drv', profile='builder', outputName='out', outputPath='output',
                          originStore='local', targetStore='local', storeDir='/nix/store')
        self.descriptor = self.described({})
        self.child = child
        self.binding = dict(request=str(child), generation='0', operation='19', claimant='82', assignment=1,
                            descriptor=self.descriptor)
        self.result = dict(derivationPath='eval.drv', outputName='out', targetStore='local', storeDir='/nix/store',
                           path='output', narHash='hash', narSize=8)

    def confirm(self, receipt):
        self.book.record('b', 't', receipt, directory='/registry')

    def described(self, changes):
        return json.dumps(dict(work='hydra-realization:1:' + json.dumps(self.route | changes)))

    def check(self, *, pending=(), binding=None, result=None, extra=None, stale=False, route=None, prior=None,
              reported='output'):
        descriptor = self.described(route or {})
        native = dict(version=2, binding=self.binding | {'descriptor': descriptor} | (binding or {}),
                      result=self.result | (result or {}),
                      closureSha256='a' * 64) | (extra or {})
        wire = json.dumps(native)
        digest = hashlib.sha256(wire.encode()).hexdigest()
        row = [self.child, 0, 'succeeded', 19, 19, 1, False, 82, 'retired-claimed', 'uid', 'quiet', digest,
               json.loads(descriptor)['work']]
        old = row.copy()
        old[4:6] = [20, 0]
        old[12] = json.loads(self.described(prior or {}))['work']
        winner = [self.child, 0, 19, 82, 1, descriptor, wire + (' ' if stale else '')]
        citation = json.dumps(dict(headlessReport=dict(outputs=[['out', reported]])))
        snapshot = {'builds': [old, row], 'children': [[self.child, 1001, citation]]}
        self.book.check([winner], snapshot, {1001: ('b', 't')}, {1001: 'eval.drv'}, {1001: 'output'}, pending=pending)

    def test_winning_result(self):
        self.check(pending=[1001])
        with self.assertRaises(AssertionError):
            self.check()
        self.confirm(self.receipt)
        self.check()
        with self.assertRaises(AssertionError):
            self.check(pending=[1001])
        for changes in [{'stale': True}, {'extra': {'version': 1}}, {'extra': {'closureSha256': 'f' * 64}},
                        *({'binding': {k: v}} for k, v in dict(request=self.child, assignment=0, operation='82',
                                                               claimant='19', descriptor='other', generation='1').items()),
                        *({'result': {k: v}} for k, v in dict(narHash='other', narSize=9, path='other', outputName='dev',
                                                              derivationPath='other.drv', targetStore='other').items())]:
            with self.subTest(changes=changes), self.assertRaises(AssertionError):
                self.check(**changes)

    def test_routing_including_superseded_grant(self):
        self.confirm(self.receipt)
        self.check()
        for field in self.route:
            for target in ('route', 'prior'):
                # The descriptor, native binding and success digest agree.
                with self.subTest(target=target, field=field), self.assertRaisesRegex(AssertionError, 'routed launch'):
                    self.check(**{target: {field: 'other'}})
        for path in ('other', None):
            with self.subTest(path=path), self.assertRaisesRegex(AssertionError, 'reported output'):
                self.check(reported=path)

    def test_recovered_run_log(self):
        run = SimpleNamespace(trigger_id='t', lane='b', epoch='42', run_id=1001, output='output')
        first = SimpleNamespace(request=self.child, operation=20, claimant=19, actor='gone', retirement='private')
        next_actor = SimpleNamespace(request=self.child, operation=19, claimant=82, actor='new', retirement=None)
        # Same worker on more than one job. Only the exact assignments count.
        physical = {(1001, 1): next_actor, (2, 1): first, (1001, 0): first}
        self.assertIsNone(self.book.recovered_run(run, physical))
        self.confirm(self.receipt)
        self.check()
        summary = self.book.recovered_run(run, physical)
        self.assertEqual(summary, dict(lane='b', trigger='t', epoch='42', run=1001, request=str(self.child),
                                       assignments=[dict(assignment=0, operation=20, claimant=19, actor='gone'),
                                                    dict(assignment=1, operation=19, claimant=82, actor='new')],
                                       path='output', narHash='hash', narSize=8, closureSha256='a' * 64))
        self.assertIsNone(self.book.recovered_run(run, physical))
        run.epoch = '43'
        with self.assertRaises(AssertionError):
            self.book.recovered_run(run, physical)

    def test_receiver_binding_and_clean_disk(self):
        self.confirm(self.receipt)
        self.confirm(self.receipt | {'reference': json.dumps(self.handle | {'identity': 'f' * 64})})
        self.check()
        with self.assertRaises(AssertionError):
            self.confirm(self.receipt | {'closureSha256': '9' * 64})
        no_dir = self.handle.copy()
        del no_dir['directory']
        with self.assertRaises(AssertionError):
            self.confirm(self.receipt | {'reference': json.dumps(no_dir)})
        for handle in [dict(destination='different'), dict(identity=''), dict(directory='/other'),
                       dict(key=self.key[:-1] + '0'), dict(key=self.key.replace('history', 'other'))]:
            self.book = RecoveryBook('history', 'receiver')
            with self.subTest(change=handle), self.assertRaises(AssertionError):
                self.confirm(self.receipt | {'reference': json.dumps(self.handle | handle)})
                self.check()
