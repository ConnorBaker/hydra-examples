"""Check the PostgreSQL and Garage fixture boundaries without starting guests."""
import unittest
from unittest.mock import Mock

from bootstrap import provision_garage, start_storage
from patroni import live_writer


class Infrastructure(unittest.TestCase):
    def test_distinct_stores(self):
        node = Mock()
        node.succeed.side_effect = lambda cmd: cmd.split()[-1]
        start_storage(node, 55)
        self.assertEqual(provision_garage(node), ('publisher', 'receiver'))
        self.assertEqual([args[0] for args, _ in node.wait_for_unit.call_args_list],
                         ['postgresql-setup.service', 'garage.service'])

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

if __name__ == "__main__":
    unittest.main(verbosity=2)
