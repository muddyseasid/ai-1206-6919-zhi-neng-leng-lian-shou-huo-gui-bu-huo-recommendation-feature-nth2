"""Offline PSI drift, causal leakage verification, and empty-group safe cohort evaluation."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .contracts import (
    CohortEvaluationMetrics,
    DriftAuditReport,
    PsiEvaluationResult,
)


def compute_psi(
    baseline_values: Sequence[float],
    current_values: Sequence[float],
    bin_edges: Sequence[float],
    eps: float = 1e-6,
) -> PsiEvaluationResult:
    """Compute Population Stability Index safely without ZeroDivisionError on empty slices."""
    if len(bin_edges) < 2:
        return PsiEvaluationResult(
            psi_value=None,
            status_code="INVALID_BIN_EDGES",
            baseline_count=len(baseline_values),
            current_count=len(current_values),
        )
    if not baseline_values:
        return PsiEvaluationResult(
            psi_value=None,
            status_code="EMPTY_BASELINE",
            baseline_count=0,
            current_count=len(current_values),
        )
    if not current_values:
        return PsiEvaluationResult(
            psi_value=None,
            status_code="EMPTY_CURRENT",
            baseline_count=len(baseline_values),
            current_count=0,
        )

    num_bins = len(bin_edges) - 1
    base_counts = [0] * num_bins
    curr_counts = [0] * num_bins

    def bucket_for(val: float) -> int:
        if val < bin_edges[0]:
            return 0
        for idx in range(num_bins):
            if bin_edges[idx] <= val < bin_edges[idx + 1]:
                return idx
        return num_bins - 1

    for x in baseline_values:
        if math.isfinite(float(x)):
            base_counts[bucket_for(float(x))] += 1
    for x in current_values:
        if math.isfinite(float(x)):
            curr_counts[bucket_for(float(x))] += 1

    base_total = sum(base_counts)
    curr_total = sum(curr_counts)
    if base_total == 0:
        return PsiEvaluationResult(
            psi_value=None,
            status_code="EMPTY_BASELINE",
            baseline_count=0,
            current_count=curr_total,
        )
    if curr_total == 0:
        return PsiEvaluationResult(
            psi_value=None,
            status_code="EMPTY_CURRENT",
            baseline_count=base_total,
            current_count=0,
        )

    contributions: list[float] = []
    psi_sum = 0.0
    for b_cnt, c_cnt in zip(base_counts, curr_counts):
        p_base = max(b_cnt / base_total, eps)
        p_curr = max(c_cnt / curr_total, eps)
        contrib = (p_curr - p_base) * math.log(p_curr / p_base)
        contributions.append(round(contrib, 8))
        psi_sum += contrib

    return PsiEvaluationResult(
        psi_value=round(psi_sum, 8),
        status_code="OK",
        baseline_count=base_total,
        current_count=curr_total,
        bin_contributions=tuple(contributions),
    )


def evaluate_cohort(
    cohort_id: str,
    records: Sequence[Mapping[str, Any]],
) -> CohortEvaluationMetrics:
    """Evaluate leakage, fallback rate, and restock precision/recall with zero-positive protection."""
    n = len(records)
    if n == 0:
        return CohortEvaluationMetrics(
            cohort_id=cohort_id,
            sample_count=0,
            positive_count=0,
            predicted_positive_count=0,
            leak_count=0,
            fallback_count=0,
            leakage_rate=None,
            outage_fallback_rate=None,
            precision=None,
            recall=None,
            f1=None,
            status_code="EMPTY_COHORT",
        )

    leak_count = 0
    fallback_count = 0
    tp = 0
    fp = 0
    fn = 0
    pos_count = 0
    pred_pos_count = 0

    for row in records:
        event_ts = row.get("event_ts")
        cutoff_ts = row.get("cutoff_ts")
        ts_leaked = (
            event_ts is not None
            and cutoff_ts is not None
            and float(event_ts) > float(cutoff_ts)
        )
        if bool(row.get("leak_detected", False)) or ts_leaked:
            leak_count += 1
        if int(row.get("fallback_tier", 1)) != 1:
            fallback_count += 1

        y_true = bool(row.get("true_out_of_stock", False))
        y_pred = bool(row.get("pred_restock", False))
        if y_true:
            pos_count += 1
        if y_pred:
            pred_pos_count += 1
        if y_true and y_pred:
            tp += 1
        elif not y_true and y_pred:
            fp += 1
        elif y_true and not y_pred:
            fn += 1

    leak_rate = round(leak_count / n, 6)
    fallback_rate = round(fallback_count / n, 6)

    if pos_count == 0 and pred_pos_count == 0:
        return CohortEvaluationMetrics(
            cohort_id=cohort_id,
            sample_count=n,
            positive_count=0,
            predicted_positive_count=0,
            leak_count=leak_count,
            fallback_count=fallback_count,
            leakage_rate=leak_rate,
            outage_fallback_rate=fallback_rate,
            precision=None,
            recall=None,
            f1=None,
            status_code="NO_POSITIVE_SAMPLES",
        )

    precision = round(tp / (tp + fp), 6) if (tp + fp) > 0 else 0.0
    recall = round(tp / (tp + fn), 6) if (tp + fn) > 0 else None
    if precision is not None and recall is not None and (precision + recall) > 0.0:
        f1 = round(2.0 * precision * recall / (precision + recall), 6)
    elif precision == 0.0 and recall == 0.0:
        f1 = 0.0
    else:
        f1 = None

    status = "NO_POSITIVE_SAMPLES" if pos_count == 0 else (
        "ZERO_PREDICTED_POSITIVES" if pred_pos_count == 0 else "OK"
    )
    return CohortEvaluationMetrics(
        cohort_id=cohort_id,
        sample_count=n,
        positive_count=pos_count,
        predicted_positive_count=pred_pos_count,
        leak_count=leak_count,
        fallback_count=fallback_count,
        leakage_rate=leak_rate,
        outage_fallback_rate=fallback_rate,
        precision=precision,
        recall=recall,
        f1=f1,
        status_code=status,
    )


class ShelfDriftEvaluator:
    """Offline evaluation harness for distribution shift, leakage, and outage fallback rates."""

    def __init__(
        self,
        psi_warning_threshold: float = 0.1,
        psi_alert_threshold: float = 0.25,
        outage_fallback_alert_rate: float = 0.35,
    ) -> None:
        self.psi_warning_threshold = float(psi_warning_threshold)
        self.psi_alert_threshold = float(psi_alert_threshold)
        self.outage_fallback_alert_rate = float(outage_fallback_alert_rate)

    def evaluate_slices(
        self,
        baseline_scores: Sequence[float],
        current_scores: Sequence[float],
        bin_edges: Sequence[float],
        cohorts: Sequence[Mapping[str, Any]],
    ) -> DriftAuditReport:
        psi_res = compute_psi(baseline_scores, current_scores, bin_edges)
        cohort_metrics: list[CohortEvaluationMetrics] = []
        total_records = 0
        total_leaks = 0
        total_fallbacks = 0
        status_map: dict[str, str] = {}

        for cohort in cohorts:
            cid = str(cohort.get("cohort_id") or "unnamed-cohort")
            recs = cohort.get("records") or []
            metrics = evaluate_cohort(cid, recs)
            cohort_metrics.append(metrics)
            status_map[cid] = metrics.status_code
            total_records += metrics.sample_count
            total_leaks += metrics.leak_count
            total_fallbacks += metrics.fallback_count

        overall_fallback = round(total_fallbacks / total_records, 6) if total_records > 0 else None

        alerts: list[str] = []
        if psi_res.status_code != "OK":
            alerts.append(f"PSI_UNAVAILABLE:{psi_res.status_code}")
        elif psi_res.psi_value is not None:
            if psi_res.psi_value >= self.psi_alert_threshold:
                alerts.append("PSI_ALERT")
            elif psi_res.psi_value >= self.psi_warning_threshold:
                alerts.append("PSI_WARNING")

        if total_leaks > 0:
            alerts.append("LEAKAGE_DETECTED")
        if overall_fallback is not None and overall_fallback >= self.outage_fallback_alert_rate:
            alerts.append("HIGH_OUTAGE_FALLBACK")
        if total_records == 0:
            alerts.append("ALL_COHORTS_EMPTY")

        return DriftAuditReport(
            psi_result=psi_res,
            cohorts=tuple(cohort_metrics),
            overall_leak_count=total_leaks,
            overall_fallback_rate=overall_fallback,
            alert_codes=tuple(alerts) if alerts else ("HEALTHY",),
            cohort_status_summary=status_map,
        )
