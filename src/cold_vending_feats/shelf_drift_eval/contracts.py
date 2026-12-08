"""Public contracts for shelf_drift_eval."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping


@dataclass(frozen=True)
class PsiEvaluationResult:
    """Population Stability Index calculation outcome with explicit empty-slice state."""

    psi_value: float | None
    status_code: str
    baseline_count: int
    current_count: int
    bin_contributions: tuple[float, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CohortEvaluationMetrics:
    """Per-cohort leakage, outage fallback rate, and restock classification metrics."""

    cohort_id: str
    sample_count: int
    positive_count: int
    predicted_positive_count: int
    leak_count: int
    fallback_count: int
    leakage_rate: float | None
    outage_fallback_rate: float | None
    precision: float | None
    recall: float | None
    f1: float | None
    status_code: str


@dataclass(frozen=True)
class DriftAuditReport:
    """Offline health report across feature drift, causal integrity, and probe availability."""

    psi_result: PsiEvaluationResult
    cohorts: tuple[CohortEvaluationMetrics, ...]
    overall_leak_count: int
    overall_fallback_rate: float | None
    alert_codes: tuple[str, ...]
    cohort_status_summary: Mapping[str, str]
