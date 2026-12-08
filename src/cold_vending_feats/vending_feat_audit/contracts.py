"""Public contracts for vending_feat_audit."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class AuditFrameEvent:
    """Lineage and outage record submitted to the audit ledger."""

    frame_id: str
    cabinet_id: str
    store_id: str
    schema_gen: str
    config_hash: str
    fallback_tier: int
    fallback_reason: str
    truncated_future_count: int
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AuditChainEntry:
    """Persisted tamper-evident ledger record."""

    seq_id: int
    frame_id: str
    cabinet_id: str
    store_id: str
    schema_gen: str
    config_hash: str
    fallback_tier: int
    fallback_reason: str
    truncated_future_count: int
    prev_entry_hash: str
    entry_hash: str
    recorded_at: str


@dataclass(frozen=True)
class AuditDigestSummary:
    """Aggregated ledger summary bound to active config_hash."""

    config_hash: str
    total_entries: int
    tier_counts: Mapping[int, int]
    total_truncated_future: int
    chain_valid: bool
    broken_seq_id: int | None
    cache_hit: bool = False
