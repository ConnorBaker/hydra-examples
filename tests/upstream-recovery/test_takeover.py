"""Check the accounting classifier without claiming to run PostgreSQL."""
import unittest

from diagnose import ACTIVATION, STAGED
from takeover import compare


class Coverage(unittest.TestCase):
    def setUp(self):
        self.successor = 'b|1001|0|1|1|3'
        self.others = [f'b|{n}|0|0|0|3|1' for n in (1002, 1003, 1004)]
        self.four = [self.successor + '|1', *self.others]
        self.paired = ['b|1001|0|0|0|3|1', *self.four]
        self.fifth = 'a|1|0|0|0|3|1'

    def test_exact_release_and_unrelated_charges(self):
        summary = 'H15 before released=1 local=4 used=4 free=0 admitted=false'
        for rev in (ACTIVATION, STAGED):
            self.assertFalse(compare(rev, 'before', summary, (self.four, self.four, [])))
            for rows in (self.four[1:], self.four + self.four[:1], self.four[:3] + self.four[:1]):
                with self.assertRaises(AssertionError):
                    compare(rev, 'before', summary, (rows, rows, []))

    def test_distinct_staging_callers(self):
        summary = 'H15 between released=0 local=4 used=4 free=0 admitted=false'
        def result(tokens):
            return compare(STAGED, 'between', summary, (self.four, self.paired, [(self.successor, '0', tokens)]))
        self.assertFalse(result(['caller-2']))
        for tokens in ([], ['caller-1'], ['caller-1', 'caller-2'], ['caller-2', 'caller-2']):
            with self.assertRaises(AssertionError):
                result(tokens)

    def test_require_observed_fifth_grant_and_exact_missing_successor(self):
        summary = 'H15 between released=1 local=4 used=3 free=1 admitted=true'
        local = [self.fifth, *self.four]
        group = [self.fifth, *self.others]
        self.assertTrue(compare(ACTIVATION, 'between', summary, (local, group, [])))
        for report, held, common in [(summary, self.four, group), (summary, local, local[:-1]),
                                     (summary.replace('used=3', 'used=4'), local, group), ('', local, group)]:
            with self.assertRaises(AssertionError):
                compare(ACTIVATION, 'between', report, (held, common, []))
