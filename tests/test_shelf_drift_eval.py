import unittest

from cold_vending_feats.shelf_drift_eval import (
    ShelfDriftEvaluator,
    compute_psi,
    evaluate_cohort,
)


class TestShelfDriftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = ShelfDriftEvaluator(
            psi_warning_threshold=0.1,
            psi_alert_threshold=0.25,
            outage_fallback_alert_rate=0.35,
        )

    def test_empty_cohort_and_zero_positive_safe(self) -> None:
        empty_metrics = evaluate_cohort("empty-slice", [])
        self.assertEqual(empty_metrics.status_code, "EMPTY_COHORT")
        self.assertIsNone(empty_metrics.leakage_rate)
        self.assertIsNone(empty_metrics.recall)

        zero_pos = evaluate_cohort(
            "quiet-night",
            [
                {"event_ts": 100, "cutoff_ts": 200, "fallback_tier": 3, "true_out_of_stock": False, "pred_restock": False},
                {"event_ts": 150, "cutoff_ts": 200, "fallback_tier": 3, "true_out_of_stock": False, "pred_restock": False},
            ],
        )
        self.assertEqual(zero_pos.status_code, "NO_POSITIVE_SAMPLES")
        self.assertEqual(zero_pos.outage_fallback_rate, 1.0)
        self.assertIsNone(zero_pos.precision)
        self.assertIsNone(zero_pos.recall)

    def test_psi_empty_baseline_or_current_returns_explicit_status(self) -> None:
        res_base = compute_psi([], [1.0, 2.0], [0.0, 1.5, 3.0])
        res_curr = compute_psi([1.0, 2.0], [], [0.0, 1.5, 3.0])
        res_edges = compute_psi([1.0], [1.0], [0.0])
        self.assertEqual(res_base.status_code, "EMPTY_BASELINE")
        self.assertEqual(res_curr.status_code, "EMPTY_CURRENT")
        self.assertEqual(res_edges.status_code, "INVALID_BIN_EDGES")

    def test_identical_distributions_yield_near_zero_psi(self) -> None:
        vals = [1.2, 1.8, 2.3, 2.7, 3.4, 3.9, 4.5, 5.1]
        res = compute_psi(vals, vals, [0.0, 2.0, 3.5, 6.0])
        self.assertEqual(res.status_code, "OK")
        self.assertAlmostEqual(res.psi_value, 0.0, places=8)

    def test_shifted_distribution_triggers_psi_alert(self) -> None:
        base = [1.1, 1.3, 1.5, 1.7, 1.9] * 4
        shifted = [4.2, 4.5, 4.8, 5.1, 5.5] * 4
        report = self.evaluator.evaluate_slices(
            baseline_scores=base,
            current_scores=shifted,
            bin_edges=[0.0, 2.0, 4.0, 6.0],
            cohorts=[
                {
                    "cohort_id": "east-cbd",
                    "records": [
                        {"event_ts": 100, "cutoff_ts": 200, "fallback_tier": 1, "true_out_of_stock": True, "pred_restock": True},
                    ],
                }
            ],
        )
        self.assertIn("PSI_ALERT", report.alert_codes)

    def test_future_timestamp_leak_detected_and_counted(self) -> None:
        metrics = evaluate_cohort(
            "leak-check",
            [
                {"event_ts": 100, "cutoff_ts": 200, "fallback_tier": 1, "true_out_of_stock": True, "pred_restock": True},
                {"event_ts": 250, "cutoff_ts": 200, "fallback_tier": 1, "true_out_of_stock": True, "pred_restock": False},
            ],
        )
        self.assertEqual(metrics.leak_count, 1)
        self.assertEqual(metrics.leakage_rate, 0.5)
        self.assertEqual(metrics.recall, 0.5)

    def test_all_empty_cohorts_sets_all_cohorts_empty_alert(self) -> None:
        report = self.evaluator.evaluate_slices(
            baseline_scores=[1.0, 2.5],
            current_scores=[1.2, 2.6],
            bin_edges=[0.0, 2.0, 4.0],
            cohorts=[{"cohort_id": "empty-a", "records": []}],
        )
        self.assertIn("ALL_COHORTS_EMPTY", report.alert_codes)
        self.assertIsNone(report.overall_fallback_rate)
