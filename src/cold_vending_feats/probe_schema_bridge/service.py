"""Multi-generation feature contract bridge, unit conversion, and config-bound memo cache."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

from .contracts import BridgedProbeFeatures, SchemaBridgePolicy, assign_half_open_bin

_SUPPORTED_GENS = frozenset({"v1", "v2", "v3"})


def convert_temp_to_celsius(value: float | None, unit: str) -> tuple[float | None, str | None]:
    """Convert Fahrenheit or Kelvin probe readings into canonical Celsius."""
    if value is None:
        return None, None
    norm_unit = unit.strip().upper()
    if norm_unit in {"C", "CELSIUS"}:
        return float(value), None
    if norm_unit in {"F", "FAHRENHEIT"}:
        return (float(value) - 32.0) * 5.0 / 9.0, "TEMP_F_TO_C"
    if norm_unit in {"K", "KELVIN"}:
        return float(value) - 273.15, "TEMP_K_TO_C"
    raise ValueError(f"Unsupported temperature unit: {unit!r}")


def convert_door_signal_per_hr(value: float | None, signal_key: str) -> tuple[float | None, str | None]:
    """Normalize v1 15-min door triggers or v2 hourly counts into hourly door frequency."""
    if value is None:
        return None, None
    key = signal_key.strip()
    if key == "door_events_15m":
        return float(value) * 4.0, "DOOR_15M_SCALED_4X"
    if key == "door_open_count_1h":
        return float(value), "DOOR_1H_ALIAS_MAPPED"
    return float(value), None


class ProbeSchemaBridge:
    """Bridges v1/v2/v3 vending telemetry into a unified feature contract with hash-keyed cache."""

    def __init__(self, policy: SchemaBridgePolicy) -> None:
        self._policy = policy
        self._memo: dict[str, BridgedProbeFeatures] = {}
        self._invalidation_count = 0

    @property
    def active_config_hash(self) -> str:
        return self._policy.config_hash

    @property
    def cache_size(self) -> int:
        return len(self._memo)

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_for_policy(self, new_policy: SchemaBridgePolicy) -> int:
        """Drop all cached bridged records when policy config_hash or schema shifts."""
        cleared = len(self._memo)
        self._memo.clear()
        self._policy = new_policy
        self._invalidation_count += 1
        return cleared

    def _cache_key(self, payload: Mapping[str, Any]) -> str:
        # 货道销量/库存纳入缓存键：同一 event_ts 的销量更正必须 miss 旧缓存并重算
        # total_sales_2h / mean_fill_ratio 等销量特征，避免门店拿到更正前的补货分。
        shelf_slots = payload.get("shelf_slots") or ()
        shelf_fingerprint: list[dict[str, Any]] = []
        for slot in shelf_slots:
            if hasattr(slot, "fill_ratio"):
                shelf_fingerprint.append(
                    {
                        "slot_id": getattr(slot, "slot_id", ""),
                        "stock_qty": float(getattr(slot, "stock_qty", 0.0)),
                        "capacity": float(getattr(slot, "capacity", 0.0)),
                        "sales_2h": float(getattr(slot, "sales_2h", 0.0)),
                        "temp_delta_c": float(getattr(slot, "temp_delta_c", 0.0)),
                    }
                )
            elif isinstance(slot, Mapping):
                shelf_fingerprint.append(
                    {
                        "slot_id": slot.get("slot_id"),
                        "stock_qty": slot.get("stock_qty"),
                        "capacity": slot.get("capacity"),
                        "sales_2h": slot.get("sales_2h"),
                        "temp_delta_c": slot.get("temp_delta_c"),
                    }
                )
        canonical = json.dumps(
            {
                "config_hash": self._policy.config_hash,
                "cabinet_id": payload.get("cabinet_id"),
                "schema_gen": payload.get("schema_gen"),
                "event_epoch_sec": payload.get("event_epoch_sec"),
                "raw_temp_value": payload.get("raw_temp_value"),
                "temp_unit": payload.get("temp_unit"),
                "raw_humidity_pct": payload.get("raw_humidity_pct"),
                "raw_door_signal": payload.get("raw_door_signal"),
                "door_signal_key": payload.get("door_signal_key"),
                "shelf_slots": shelf_fingerprint,
            },
            sort_keys=True,
            ensure_ascii=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def bridge_record(
        self,
        cabinet_id: str,
        source_schema_gen: str,
        raw_temp_value: float | None,
        temp_unit: str,
        raw_humidity_pct: float | None,
        raw_door_signal: float | None,
        door_signal_key: str,
        shelf_slots: Sequence[Any] = (),
        event_epoch_sec: float = 0.0,
        expected_config_hash: str | None = None,
    ) -> BridgedProbeFeatures:
        """Align a single cabinet observation to the active contract generation."""
        if expected_config_hash and expected_config_hash != self._policy.config_hash:
            raise ValueError(
                f"STALE_CONFIG_HASH: expected {self._policy.config_hash}, got {expected_config_hash}"
            )
        gen = source_schema_gen.strip().lower()
        if gen not in _SUPPORTED_GENS:
            raise ValueError(f"UNSUPPORTED_SCHEMA_GEN:{source_schema_gen}")

        key = self._cache_key({
            "cabinet_id": cabinet_id,
            "schema_gen": gen,
            "event_epoch_sec": event_epoch_sec,
            "raw_temp_value": raw_temp_value,
            "temp_unit": temp_unit,
            "raw_humidity_pct": raw_humidity_pct,
            "raw_door_signal": raw_door_signal,
            "door_signal_key": door_signal_key,
            # 传入完整货道内容而非仅数量：销量/库存更正必须改变缓存键
            "shelf_slots": shelf_slots,
        })
        cached = self._memo.get(key)
        if cached is not None and cached.config_hash == self._policy.config_hash:
            return BridgedProbeFeatures(
                cabinet_id=cached.cabinet_id,
                source_schema_gen=cached.source_schema_gen,
                target_schema_gen=cached.target_schema_gen,
                config_hash=cached.config_hash,
                zone_temp_c=cached.zone_temp_c,
                zone_humidity_pct=cached.zone_humidity_pct,
                door_open_freq_hr=cached.door_open_freq_hr,
                temp_bin_idx=cached.temp_bin_idx,
                door_freq_bin_idx=cached.door_freq_bin_idx,
                mean_fill_ratio=cached.mean_fill_ratio,
                total_sales_2h=cached.total_sales_2h,
                cache_hit=True,
                migration_notes=cached.migration_notes,
            )

        notes: list[str] = []
        if gen != self._policy.schema_gen:
            notes.append(f"SCHEMA_BRIDGED_{gen.upper()}_TO_{self._policy.schema_gen.upper()}")

        temp_c, temp_note = convert_temp_to_celsius(raw_temp_value, temp_unit)
        if temp_note:
            notes.append(temp_note)

        door_hr, door_note = convert_door_signal_per_hr(raw_door_signal, door_signal_key)
        if door_note:
            notes.append(door_note)

        humidity_pct = raw_humidity_pct
        if gen == "v1" and humidity_pct is None:
            notes.append("V1_HUMIDITY_ABSENT_DEFERRED")

        fill_ratios: list[float] = []
        total_sales = 0.0
        for slot in shelf_slots:
            if hasattr(slot, "fill_ratio"):
                fill_ratios.append(float(slot.fill_ratio))
                total_sales += float(getattr(slot, "sales_2h", 0.0))
            elif isinstance(slot, Mapping):
                cap = float(slot.get("capacity", 10.0) or 10.0)
                stk = float(slot.get("stock_qty", 0.0) or 0.0)
                fill_ratios.append(max(0.0, min(1.0, stk / max(cap, 1e-9))))
                total_sales += float(slot.get("sales_2h", 0.0) or 0.0)

        mean_fill = sum(fill_ratios) / len(fill_ratios) if fill_ratios else 0.0
        temp_bin = assign_half_open_bin(temp_c, self._policy.temp_bin_edges_c)
        door_bin = assign_half_open_bin(door_hr, self._policy.door_freq_bin_edges_per_hr)

        result = BridgedProbeFeatures(
            cabinet_id=cabinet_id,
            source_schema_gen=gen,
            target_schema_gen=self._policy.schema_gen,
            config_hash=self._policy.config_hash,
            zone_temp_c=None if temp_c is None else round(temp_c, 6),
            zone_humidity_pct=None if humidity_pct is None else round(float(humidity_pct), 6),
            door_open_freq_hr=None if door_hr is None else round(door_hr, 6),
            temp_bin_idx=temp_bin,
            door_freq_bin_idx=door_bin,
            mean_fill_ratio=round(mean_fill, 6),
            total_sales_2h=round(total_sales, 6),
            cache_hit=False,
            migration_notes=tuple(notes),
        )
        self._memo[key] = result
        return result
