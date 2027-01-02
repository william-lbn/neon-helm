import unittest

from standard_compute_range_reports import ceiling_window, report_slice, verify_slice


def point(ms, **kw):
    values = dict(stage="continuation", api=2, vm=2, target=2,
                  apiPhase="Running", vmPhase="Running", ms=ms)
    values.update(kw)
    return values


class ReportTest(unittest.TestCase):
    def test_allows_only_the_next_unseen_anchor(self):
        verify_slice([], 1, 2, 7, 7, 2, 32)
        for left in (1, 2, 4):
            with self.assertRaises(ValueError):
                verify_slice([[1, 2]], left, 5, 7, 7, 2, 32)
        verify_slice([[1, 2]], 3, 4, 5, 5, 2, 32)

    def test_distinct_reports_count_every_directed_pair(self):
        for size in (3, 17, 100):
            for first in (1, 2, size):
                for left in range(first, size + int(first > 1), 3):
                    right, sql, count = report_slice(size, first, left, 3)
                    self.assertIn("a.id < b.id" if first == 1 else "a.id > b.id", sql)
                    self.assertIn(f"a.id BETWEEN {left} AND {right}", sql)
                    self.assertEqual(count, sum(1 for i in range(left, right + 1)
                                                for j in range(1, size + 1)
                                                if (i < j if first == 1 else i > j)))

    def test_final_anchor_is_included(self):
        self.assertEqual(report_slice(10000, 10000, 10000, 64)[::2], (10000, 9999))
        self.assertEqual(report_slice(10000, 1, 9999, 64)[::2], (9999, 1))

    def test_rejects_invalid_bounds_and_results(self):
        for args in ((7, 1, 7, 1), (7, 2, 1, 3), (7, 1, 1, 0), (7, True, 3, 4)):
            with self.assertRaises(ValueError):
                report_slice(*args)
        for count, value in ((1, 1), (2, -1), (2, 65)):
            with self.assertRaises(ValueError):
                verify_slice([], 1, 1, 2, count, value, 32)

    def test_short_or_interrupted_ceiling_is_not_a_pass(self):
        self.assertEqual(ceiling_window([point(1)], 2, 11), 0)
        for state in (dict(api=1), dict(vm=1), dict(target=1), dict(vmPhase="Pending"),
                      dict(stage="settle")):
            self.assertEqual(ceiling_window([point(1), point(10, **state), point(20)], 2, 30), 0)
        with self.assertRaises(ValueError):
            ceiling_window([point(1, vm=3)], 2, 11)

    def test_requires_fresh_steady_samples(self):
        self.assertEqual(ceiling_window([point(1), point(11), point(21)], 2, 10), 20)
        self.assertEqual(ceiling_window([point(1), point(12), point(22)], 2, 10), 10)
        with self.assertRaises(ValueError):
            ceiling_window([point(5), point(5)], 2, 10)
