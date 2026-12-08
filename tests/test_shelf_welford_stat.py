import unittest

from cold_vending_feats.shelf_welford_stat import (
    OnlineWelfordAccumulator,
    ShelfWelfordStatService,
    WelfordNormConfig,
    decimal_reference_zscores,
    standardize_channel_values,
)


class TestShelfWelfordStat(unittest.TestCase):
    def test_large_offset_and_zero_variance_stability(self) -> None:
        offset_series = [1_000_000.0 + d for d in (0.1, 0.2, 0.3, 0.4, 0.5)]
        z_vals, summary = standardize_channel_values(offset_series, "kelvin_offset")
        ref = decimal_reference_zscores(offset_series)

        self.assertGreater(summary.variance, 0.0)
        self.assertFalse(summary.is_zero_variance)
        for a, b in zip(z_vals, ref):
            self.assertLess(abs(a - b), 1e-8)

        const_series = [42.0, 42.0, 42.0, 42.0]
        const_z, const_summary = standardize_channel_values(const_series, "constant_shelf")
        self.assertEqual(const_z, (0.0, 0.0, 0.0, 0.0))
        self.assertTrue(const_summary.is_zero_variance)
        self.assertEqual(const_summary.diagnostic_code, "ZERO_VARIANCE_CHANNEL")

    def test_parallel_welford_merge_matches_single_pass(self) -> None:
        full = [1.5, 2.2, 3.8, 4.1, 7.9, 8.3, 12.0]
        acc_all = OnlineWelfordAccumulator("sales")
        acc_all.update_many(full)
        sum_all = acc_all.finalize()

        acc_left = OnlineWelfordAccumulator("sales")
        acc_left.update_many(full[:3])
        acc_right = OnlineWelfordAccumulator("sales")
        acc_right.update_many(full[3:])
        acc_left.merge(acc_right)
        sum_merged = acc_left.finalize()

        self.assertEqual(sum_merged.count, sum_all.count)
        self.assertAlmostEqual(sum_merged.mean, sum_all.mean, places=10)
        self.assertAlmostEqual(sum_merged.variance, sum_all.variance, places=10)

    def test_empty_channel_and_single_sample_safe(self) -> None:
        empty_z, empty_sum = standardize_channel_values([], "empty")
        self.assertEqual(empty_z, ())
        self.assertEqual(empty_sum.diagnostic_code, "EMPTY_CHANNEL")

        one_z, one_sum = standardize_channel_values([5.5], "singleton")
        self.assertEqual(one_z, (0.0,))
        self.assertTrue(one_sum.is_zero_variance)

    def test_cabinet_shelf_matrix_standardization(self) -> None:
        svc = ShelfWelfordStatService()
        slots = [
            {"stock_qty": 2, "capacity": 10, "sales_2h": 8, "temp_delta_c": 0.2},
            {"stock_qty": 5, "capacity": 10, "sales_2h": 5, "temp_delta_c": 0.2},
            {"stock_qty": 8, "capacity": 10, "sales_2h": 2, "temp_delta_c": 0.2},
        ]
        res = svc.standardize_cabinet_shelves("00419", slots)
        self.assertEqual(len(res.standardized_matrix), 3)
        self.assertEqual(res.zero_variance_channels, ("temp_delta_c",))
        for row in res.standardized_matrix:
            self.assertEqual(row[2], 0.0)

    def test_non_finite_input_rejected(self) -> None:
        acc = OnlineWelfordAccumulator("sales")
        with self.assertRaises(ValueError):
            acc.update(float("nan"))

    def test_invalid_norm_config_rejected(self) -> None:
        with self.assertRaises(ValueError):
            WelfordNormConfig(eps=0.0)
        with self.assertRaises(ValueError):
            WelfordNormConfig(ddof=2)
