"""Temporal cutoff enforcement, leading-zero ID preservation, and sentinel detection."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import re
from typing import Any, Mapping, Sequence

from .contracts import (
    GuardedTelemetryRecord,
    ShelfObservation,
    StreamGuardSummary,
    is_null_sentinel,
)

_CABINET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,32}$")


def parse_utc_epoch(raw_ts: Any) -> float:
    """Parse ISO-8601 (Z or explicit offset) or numeric timestamp into UTC epoch seconds."""
    if isinstance(raw_ts, bool) or raw_ts is None:
        raise ValueError("Missing timestamp")
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val):
            raise ValueError("Non-finite numeric timestamp")
        return val
    if isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            raise ValueError("Empty timestamp string")
        if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
            return float(text)
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    raise ValueError(f"Unsupported timestamp type: {type(raw_ts).__name__}")


def preserve_cabinet_id(raw_id: Any) -> str:
    """Keep cabinet identifier as an exact string without stripping leading zeros."""
    if raw_id is None or isinstance(raw_id, bool):
        raise ValueError("INVALID_CABINET_ID")
    if isinstance(raw_id, int):
        raise ValueError("CABINET_ID_MUST_BE_STRING")
    text = str(raw_id).strip()
    if not text or not _CABINET_ID_RE.match(text):
        raise ValueError(f"INVALID_CABINET_ID:{text!r}")
    return text


def parse_optional_probe_float(raw_value: Any) -> tuple[float | None, bool]:
    """Parse numeric sensor reading while separating null sentinels from physical 0.0."""
    if is_null_sentinel(raw_value):
        return None, True
    if isinstance(raw_value, bool):
        return None, True
    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
        if not math.isfinite(val):
            return None, True
        return val, False
    if isinstance(raw_value, str):
        cleaned = raw_value.strip().replace(",", "")
        if cleaned.endswith("%"):
            cleaned = cleaned[:-1].strip()
        try:
            val = float(cleaned)
        except ValueError:
            return None, True
        if not math.isfinite(val):
            return None, True
        return val, False
    return None, True


def _extract_door_signal(event: Mapping[str, Any]) -> tuple[float | None, str, bool]:
    for key in ("door_open_freq_hr", "door_open_count_1h", "door_events_15m"):
        if key in event:
            val, hit = parse_optional_probe_float(event[key])
            return val, key, hit
    return None, "door_open_freq_hr", True


def _parse_shelf_slots(raw_slots: Any) -> tuple[ShelfObservation, ...]:
    if not isinstance(raw_slots, Sequence) or isinstance(raw_slots, (str, bytes)):
        return ()
    parsed: list[ShelfObservation] = []
    for idx, item in enumerate(raw_slots):
        if not isinstance(item, Mapping):
            continue
        slot_id = str(item.get("slot_id") or f"SLOT-{idx + 1:02d}").strip()
        sku_group = str(item.get("sku_group") or "fresh_general").strip()
        stock_val, stock_null = parse_optional_probe_float(item.get("stock_qty", 0.0))
        cap_val, cap_null = parse_optional_probe_float(item.get("capacity", 10.0))
        sales_val, sales_null = parse_optional_probe_float(item.get("sales_2h", 0.0))
        delta_val, delta_null = parse_optional_probe_float(item.get("temp_delta_c", 0.0))
        parsed.append(
            ShelfObservation(
                slot_id=slot_id,
                sku_group=sku_group,
                stock_qty=0.0 if stock_null or stock_val is None else max(0.0, stock_val),
                capacity=1.0 if cap_null or cap_val is None or cap_val <= 0.0 else cap_val,
                sales_2h=0.0 if sales_null or sales_val is None else max(0.0, sales_val),
                temp_delta_c=0.0 if delta_null or delta_val is None else delta_val,
            )
        )
    return tuple(parsed)


class CabinetStreamGuard:
    """Enforce causal cutoff_ts filtering, string ID fidelity, and sentinel isolation."""

    def filter_stream(
        self,
        events: Sequence[Mapping[str, Any]],
        cutoff_ts: Any,
    ) -> StreamGuardSummary:
        cutoff_epoch = parse_utc_epoch(cutoff_ts)
        accepted: list[GuardedTelemetryRecord] = []
        truncated: list[Mapping[str, Any]] = []
        malformed: list[Mapping[str, Any]] = []
        sentinel_hits = 0
        leading_zero_ids: set[str] = set()

        for raw in events:
            if not isinstance(raw, Mapping):
                malformed.append({"reason": "NON_MAPPING_EVENT", "raw": raw})
                continue
            try:
                cabinet_id = preserve_cabinet_id(raw.get("cabinet_id"))
                event_epoch = parse_utc_epoch(raw.get("event_ts"))
            except ValueError as exc:
                malformed.append({"reason": str(exc), "cabinet_id": raw.get("cabinet_id")})
                continue

            if event_epoch > cutoff_epoch:
                truncated.append({
                    "cabinet_id": cabinet_id,
                    "event_ts": raw.get("event_ts"),
                    "event_epoch_sec": event_epoch,
                    "cutoff_epoch_sec": cutoff_epoch,
                    "reason": "FUTURE_LEAK_TRUNCATED",
                })
                continue

            if cabinet_id.startswith("0"):
                leading_zero_ids.add(cabinet_id)

            sentinel_fields: list[str] = []
            diags: list[str] = []
            temp_val, temp_hit = parse_optional_probe_float(raw.get("temp_value"))
            if temp_hit:
                sentinel_fields.append("temp_value")
            hum_val, hum_hit = parse_optional_probe_float(raw.get("humidity_value"))
            if hum_hit:
                sentinel_fields.append("humidity_value")
            door_val, door_key, door_hit = _extract_door_signal(raw)
            if door_hit:
                sentinel_fields.append(door_key)

            writeoff_val, writeoff_hit = parse_optional_probe_float(raw.get("writeoff_sales_qty"))
            return_val, return_hit = parse_optional_probe_float(raw.get("return_qty"))
            if "writeoff_sales_qty" in raw and writeoff_hit:
                sentinel_fields.append("writeoff_sales_qty")
            if "return_qty" in raw and return_hit:
                sentinel_fields.append("return_qty")

            if sentinel_fields:
                sentinel_hits += len(sentinel_fields)
                diags.append("NULL_SENTINEL_DETECTED")
            if cabinet_id.startswith("0"):
                diags.append("LEADING_ZERO_PRESERVED")

            shelf_slots = _parse_shelf_slots(raw.get("shelf_slots", ()))
            accepted.append(
                GuardedTelemetryRecord(
                    cabinet_id=cabinet_id,
                    store_id=str(raw.get("store_id") or "ST-UNKNOWN").strip(),
                    zone_key=str(raw.get("zone_key") or "default-zone").strip(),
                    cabinet_model=str(raw.get("cabinet_model") or "CV-Generic").strip(),
                    zone_type=str(raw.get("zone_type") or "chilled_fresh_0_4c").strip(),
                    schema_gen=str(raw.get("schema_gen") or "v3").strip().lower(),
                    event_epoch_sec=event_epoch,
                    cutoff_epoch_sec=cutoff_epoch,
                    raw_temp_value=temp_val,
                    temp_unit=str(raw.get("temp_unit") or "C").strip().upper(),
                    raw_humidity_pct=hum_val,
                    raw_door_signal=door_val,
                    door_signal_key=door_key,
                    shelf_slots=shelf_slots,
                    writeoff_sales_qty=writeoff_val,
                    return_qty=return_val,
                    sentinel_fields=tuple(sentinel_fields),
                    diagnostic_codes=tuple(diags),
                    raw_payload=dict(raw),
                )
            )

        return StreamGuardSummary(
            accepted_records=tuple(accepted),
            truncated_future_records=tuple(truncated),
            rejected_malformed_records=tuple(malformed),
            cutoff_epoch_sec=cutoff_epoch,
            sentinel_hit_count=sentinel_hits,
            leading_zero_cabinet_count=len(leading_zero_ids),
        )
