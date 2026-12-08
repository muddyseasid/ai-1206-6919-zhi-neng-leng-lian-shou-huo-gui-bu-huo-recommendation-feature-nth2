"""Public contracts for cabinet_stream_guard."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

NULL_SENTINEL_TOKENS: frozenset[str] = frozenset({
    "",
    "-",
    "--",
    "N/A",
    "NA",
    "NULL",
    "NONE",
    "NAN",
    "离线",
    "未知",
    "断连",
    "无读数",
})


@dataclass(frozen=True)
class ShelfObservation:
    """Validated shelf-level observation extracted before cutoff_ts."""

    slot_id: str
    sku_group: str
    stock_qty: float
    capacity: float
    sales_2h: float
    temp_delta_c: float

    @property
    def fill_ratio(self) -> float:
        if self.capacity <= 0.0:
            return 0.0
        ratio = self.stock_qty / self.capacity
        return max(0.0, min(1.0, ratio))


@dataclass(frozen=True)
class GuardedTelemetryRecord:
    """Normalized cabinet telemetry record guaranteed to satisfy event_ts <= cutoff_ts."""

    cabinet_id: str
    store_id: str
    zone_key: str
    cabinet_model: str
    zone_type: str
    schema_gen: str
    event_epoch_sec: float
    cutoff_epoch_sec: float
    raw_temp_value: float | None
    temp_unit: str
    raw_humidity_pct: float | None
    raw_door_signal: float | None
    door_signal_key: str
    shelf_slots: tuple[ShelfObservation, ...]
    writeoff_sales_qty: float | None
    return_qty: float | None
    sentinel_fields: tuple[str, ...] = field(default_factory=tuple)
    diagnostic_codes: tuple[str, ...] = field(default_factory=tuple)
    raw_payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StreamGuardSummary:
    """Batch filtering outcome produced by CabinetStreamGuard."""

    accepted_records: tuple[GuardedTelemetryRecord, ...]
    truncated_future_records: tuple[Mapping[str, Any], ...]
    rejected_malformed_records: tuple[Mapping[str, Any], ...]
    cutoff_epoch_sec: float
    sentinel_hit_count: int
    leading_zero_cabinet_count: int

    def latest_by_cabinet(self) -> dict[str, GuardedTelemetryRecord]:
        """Return the latest historical observation per cabinet_id strictly at or before cutoff."""
        selected: dict[str, GuardedTelemetryRecord] = {}
        for rec in self.accepted_records:
            prev = selected.get(rec.cabinet_id)
            if prev is None or rec.event_epoch_sec >= prev.event_epoch_sec:
                selected[rec.cabinet_id] = rec
        return selected


def is_null_sentinel(value: Any) -> bool:
    """Check whether a raw sensor field represents a missing sentinel rather than physical 0.0."""
    if value is None or isinstance(value, bool):
        return value is None
    if isinstance(value, (int, float)):
        import math
        return not math.isfinite(float(value))
    if isinstance(value, str):
        return value.strip().upper() in NULL_SENTINEL_TOKENS or value.strip() in NULL_SENTINEL_TOKENS
    return False
