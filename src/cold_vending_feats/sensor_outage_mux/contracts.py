"""Public contracts for sensor_outage_mux."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping


@dataclass(frozen=True)
class OutagePolicyConfig:
    """Thresholds and fallback confidence weights bound to active policy config_hash."""

    config_hash: str
    max_probe_staleness_sec: float
    temp_ood_bounds_c: Mapping[str, tuple[float, float]]
    humidity_ood_bounds_pct: tuple[float, float]
    probe_zscore_ood_limit: float = 4.5
    tier1_confidence: float = 1.0
    tier2_confidence: float = 0.78
    tier3_confidence: float = 0.52


@dataclass(frozen=True)
class PeerProbeSample:
    """Healthy peer cabinet probe observation within the same zone and cabinet model."""

    cabinet_id: str
    temp_c: float
    humidity_pct: float
    fresh: bool = True


@dataclass(frozen=True)
class StoreBaselineRecord:
    """Quiet-state store baseline fallback parameters."""

    store_id: str
    zone_type: str
    baseline_temp_c: float
    temp_std_c: float
    baseline_humidity_pct: float
    baseline_door_open_hr: float
    baseline_fill_ratio: float


@dataclass(frozen=True)
class ProbeResolutionResult:
    """Resolved environmental feature frame with outage tier and OOD diagnostics."""

    cabinet_id: str
    store_id: str
    config_hash: str
    resolved_temp_c: float | None
    resolved_humidity_pct: float | None
    fallback_tier: int
    tier_label: str
    confidence: float
    ood_rejected: bool
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    peer_sample_count: int = 0
    peer_cache_hit: bool = False
