"""Hash-chained feature lineage audit ledger and atomic os.replace JSON exporter."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Mapping

from ..wal_db import VendingWalDb
from .contracts import AuditChainEntry, AuditDigestSummary, AuditFrameEvent

GENESIS_HASH = "0" * 64


def compute_entry_hash(
    prev_entry_hash: str,
    event: AuditFrameEvent,
    recorded_at: str,
) -> str:
    """Compute deterministic SHA-256 chain hash for an audit ledger entry."""
    body = json.dumps(
        {
            "prev_entry_hash": prev_entry_hash,
            "frame_id": event.frame_id,
            "cabinet_id": event.cabinet_id,
            "store_id": event.store_id,
            "schema_gen": event.schema_gen,
            "config_hash": event.config_hash,
            "fallback_tier": event.fallback_tier,
            "fallback_reason": event.fallback_reason,
            "truncated_future_count": event.truncated_future_count,
            "payload": event.payload,
            "recorded_at": recorded_at,
        },
        sort_keys=True,
        ensure_ascii=True,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class VendingFeatAudit:
    """Persists feature frame lineage in SQLite WAL and exports snapshots atomically."""

    def __init__(self, db: VendingWalDb, active_config_hash: str = "") -> None:
        self._db = db
        self._active_config_hash = active_config_hash
        self._summary_cache: dict[str, AuditDigestSummary] = {}
        self._invalidation_count = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def summary_cache_size(self) -> int:
        return len(self._summary_cache)

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_for_policy(self, new_config_hash: str) -> int:
        """Invalidate cached audit summaries upon schema/policy config_hash change."""
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def record_frame(self, event: AuditFrameEvent) -> AuditChainEntry:
        """Append a hash-chained lineage entry under SQLite BEGIN IMMEDIATE isolation."""
        now_iso = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(event.payload, sort_keys=True, ensure_ascii=False)
        with self._db.immediate_tx() as conn:
            row = conn.execute(
                "SELECT entry_hash FROM feature_audit_ledger ORDER BY seq_id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(row["entry_hash"]) if row is not None else GENESIS_HASH
            entry_hash = compute_entry_hash(prev_hash, event, now_iso)
            cursor = conn.execute(
                """
                INSERT INTO feature_audit_ledger (
                    frame_id, cabinet_id, store_id, schema_gen, config_hash,
                    fallback_tier, fallback_reason, truncated_future_count,
                    payload_json, prev_entry_hash, entry_hash, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.frame_id,
                    event.cabinet_id,
                    event.store_id,
                    event.schema_gen,
                    event.config_hash,
                    int(event.fallback_tier),
                    event.fallback_reason,
                    int(event.truncated_future_count),
                    payload_json,
                    prev_hash,
                    entry_hash,
                    now_iso,
                ),
            )
            seq_id = int(cursor.lastrowid)
        self._summary_cache.clear()
        return AuditChainEntry(
            seq_id=seq_id,
            frame_id=event.frame_id,
            cabinet_id=event.cabinet_id,
            store_id=event.store_id,
            schema_gen=event.schema_gen,
            config_hash=event.config_hash,
            fallback_tier=int(event.fallback_tier),
            fallback_reason=event.fallback_reason,
            truncated_future_count=int(event.truncated_future_count),
            prev_entry_hash=prev_hash,
            entry_hash=entry_hash,
            recorded_at=now_iso,
        )

    def list_entries(self, limit: int = 100) -> list[AuditChainEntry]:
        with self._db.read_session() as conn:
            rows = conn.execute(
                """
                SELECT seq_id, frame_id, cabinet_id, store_id, schema_gen, config_hash,
                       fallback_tier, fallback_reason, truncated_future_count,
                       prev_entry_hash, entry_hash, recorded_at
                FROM feature_audit_ledger
                ORDER BY seq_id ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [
            AuditChainEntry(
                seq_id=int(r["seq_id"]),
                frame_id=str(r["frame_id"]),
                cabinet_id=str(r["cabinet_id"]),
                store_id=str(r["store_id"]),
                schema_gen=str(r["schema_gen"]),
                config_hash=str(r["config_hash"]),
                fallback_tier=int(r["fallback_tier"]),
                fallback_reason=str(r["fallback_reason"]),
                truncated_future_count=int(r["truncated_future_count"]),
                prev_entry_hash=str(r["prev_entry_hash"]),
                entry_hash=str(r["entry_hash"]),
                recorded_at=str(r["recorded_at"]),
            )
            for r in rows
        ]

    def verify_chain(self) -> tuple[bool, int | None]:
        """Verify cryptographic link continuity across every stored audit entry."""
        with self._db.read_session() as conn:
            rows = conn.execute(
                """
                SELECT seq_id, frame_id, cabinet_id, store_id, schema_gen, config_hash,
                       fallback_tier, fallback_reason, truncated_future_count,
                       payload_json, prev_entry_hash, entry_hash, recorded_at
                FROM feature_audit_ledger
                ORDER BY seq_id ASC
                """
            ).fetchall()
        expected_prev = GENESIS_HASH
        for r in rows:
            if str(r["prev_entry_hash"]) != expected_prev:
                return False, int(r["seq_id"])
            payload = json.loads(str(r["payload_json"]))
            ev = AuditFrameEvent(
                frame_id=str(r["frame_id"]),
                cabinet_id=str(r["cabinet_id"]),
                store_id=str(r["store_id"]),
                schema_gen=str(r["schema_gen"]),
                config_hash=str(r["config_hash"]),
                fallback_tier=int(r["fallback_tier"]),
                fallback_reason=str(r["fallback_reason"]),
                truncated_future_count=int(r["truncated_future_count"]),
                payload=payload,
            )
            recomputed = compute_entry_hash(expected_prev, ev, str(r["recorded_at"]))
            if recomputed != str(r["entry_hash"]):
                return False, int(r["seq_id"])
            expected_prev = str(r["entry_hash"])
        return True, None

    def summarize(self) -> AuditDigestSummary:
        """Compute or return cached digest summary bound to active config_hash."""
        cached = self._summary_cache.get(self._active_config_hash)
        if cached is not None:
            return AuditDigestSummary(
                config_hash=cached.config_hash,
                total_entries=cached.total_entries,
                tier_counts=cached.tier_counts,
                total_truncated_future=cached.total_truncated_future,
                chain_valid=cached.chain_valid,
                broken_seq_id=cached.broken_seq_id,
                cache_hit=True,
            )
        entries = self.list_entries(limit=10000)
        tier_counts: dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0}
        truncated_total = 0
        for item in entries:
            tier_counts[item.fallback_tier] = tier_counts.get(item.fallback_tier, 0) + 1
            truncated_total += item.truncated_future_count
        chain_valid, broken_seq = self.verify_chain()
        summary = AuditDigestSummary(
            config_hash=self._active_config_hash,
            total_entries=len(entries),
            tier_counts=tier_counts,
            total_truncated_future=truncated_total,
            chain_valid=chain_valid,
            broken_seq_id=broken_seq,
            cache_hit=False,
        )
        self._summary_cache[self._active_config_hash] = summary
        return summary

    def export_snapshot(self, target_path: str | Path) -> dict[str, Any]:
        """Atomically write audit digest and entries via same-directory temp file + os.replace."""
        dest = Path(target_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        summary = self.summarize()
        entries = self.list_entries(limit=5000)
        snapshot = {
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "active_config_hash": self._active_config_hash,
            "chain_valid": summary.chain_valid,
            "broken_seq_id": summary.broken_seq_id,
            "total_entries": summary.total_entries,
            "tier_counts": {str(k): v for k, v in summary.tier_counts.items()},
            "total_truncated_future": summary.total_truncated_future,
            "entries": [
                {
                    "seq_id": e.seq_id,
                    "frame_id": e.frame_id,
                    "cabinet_id": e.cabinet_id,
                    "store_id": e.store_id,
                    "schema_gen": e.schema_gen,
                    "config_hash": e.config_hash,
                    "fallback_tier": e.fallback_tier,
                    "fallback_reason": e.fallback_reason,
                    "truncated_future_count": e.truncated_future_count,
                    "prev_entry_hash": e.prev_entry_hash,
                    "entry_hash": e.entry_hash,
                    "recorded_at": e.recorded_at,
                }
                for e in entries
            ],
        }
        serialized = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".audit_snap_",
            suffix=".tmp",
            dir=str(dest.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return {
            "export_path": str(dest),
            "bytes_written": len(serialized.encode("utf-8")),
            "total_entries": summary.total_entries,
            "chain_valid": summary.chain_valid,
        }
