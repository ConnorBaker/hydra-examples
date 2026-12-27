"""Exercise host-side boundaries with no socket, credentials or virtual machine."""
from contextlib import nullcontext
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from bootstrap import Storage
from fixture import Inputs, Machines, run
from patroni import live_writer
from rescue import settled_fleet


class Bridge(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / 'args.json'
        self.raw = dict(flags={'paired': False}, paths={'root': '/a b/$(not-shell)'}, data={'slots': [1, 2]})
        self.file.write_text(json.dumps(self.raw))

    def test_scoped(self):
        machine = Mock()
        machine.name = 'db1'
        nodes = {'db1': machine}
        cluster = Machines(nodes=nodes, subtest=nullcontext, retry=Mock())
        nodes.clear()
        events = []

        def probe(inputs, cleanup, machines):
            cleanup.callback(events.append, 'stopped')
            self.assertIs(machines.nodes['db1'], machine)
            self.assertEqual(inputs.paths['root'], '/a b/$(not-shell)')
            self.assertIs(inputs.flags['paired'], False)
            with self.assertRaises(TypeError):
                inputs.flags['paired'] = True
            with self.assertRaises(TypeError):
                inputs.paths['root'] = '/other'
            cleanup.callback(events.append, 'released')
            raise SystemExit(42)

        with self.assertRaises(SystemExit) as exc:
            run(probe, self.file, machines=cluster)
        self.assertEqual(exc.exception.code, 42)
        self.assertEqual(events, ['released', 'stopped'])
        with self.assertRaises(ValueError):
            Machines(nodes={'db2': machine}, subtest=nullcontext, retry=Mock())

    def test_optimized_driver_refused_before_input_or_dispatch(self):
        # NixOS runs its own Python, distinct from the acceptance client.
        result = subprocess.run(
            [sys.executable, '-OB', '-c', 'import fixture; fixture.run(None, "does-not-exist")'],
            cwd=self.file.parent, capture_output=True, text=True, timeout=10,
            env={'PYTHONPATH': str(Path(sys.modules['fixture'].__file__).parent)},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Fleet fixtures require Python assertions', result.stderr)

    def test_malformed(self):
        for change in [{'extra': {}}, {'flags': {'peer': 1}}, {'paths': {'pg': 'relative'}}, {'data': []}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.file.write_text(json.dumps(self.raw | change))
                Inputs.load(self.file)

    def test_distinct_stores(self):
        for label in ('one', 'two'):
            node = Mock()
            node.succeed.side_effect = lambda cmd: cmd.split()[-1]
            storage = Storage(infra=node, garage_port=55, rds_host=label, tls_ca='/ca', bootstrap_sql='SELECT 1;',
                              admin_pw='fixture', ctrl_pw="a'b", work_pw='w', eval_a_pw='a', eval_b_pw='b')
            storage.start_storage()
            storage.bootstrap_local()
            self.assertEqual(storage.check_storage(), ('publisher', 'receiver'))
            calls = [a.args[0] for a in node.succeed.call_args_list if 'HYDRA_CONTROL_PASSWORD=' in a.args[0]]
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], calls[1])
            self.assertIn(f'PGHOST={label} ', calls[0])
            self.assertIn('PGSSLMODE=verify-full', calls[0])
            self.assertEqual(node.fail.call_count, 26)
            self.assertNotIn('fixture', repr(storage))

    def test_promotion_requires_standby(self):
        nodes = {f'db{k}': Mock() for k in range(3)}
        probe = Mock()
        probe.wait_until_succeeds.return_value = 'db1\n'
        nodes['db1'].wait_until_succeeds.return_value = 'db2\n'
        args = dict(db_nodes=nodes, db_addresses={name: name for name in nodes})
        self.assertEqual(live_writer(probe, 'db0', **args), (nodes['db1'], nodes['db2']))
        self.assertNotIn('db0', probe.wait_until_succeeds.call_args.args[0])
        self.assertIn('pg_last_wal_replay_lsn', nodes['db2'].wait_until_succeeds.call_args.args[0])
        nodes['db1'].wait_until_succeeds.return_value = 'db0'
        with self.assertRaises(AssertionError):
            live_writer(probe, 'db0', **args)

    def test_recovery_is_per_scenario(self):
        with self.assertRaises(TypeError):
            settled_fleet(None, [], None)
        node = Mock()
        node.succeed.return_value = ''
        with patch('rescue.read_evidence', return_value={}), patch('rescue.exact_evaluations', return_value=({}, None)), \
                patch('rescue.exact_builds'):
            for _ in range(2):
                book = Mock(confirmations=[])
                settled_fleet(node, [], None, recoveries=book)
                book.check.assert_called_once_with([], {}, {}, {}, {}, pending=())


if __name__ == "__main__":
    unittest.main(verbosity=2)
