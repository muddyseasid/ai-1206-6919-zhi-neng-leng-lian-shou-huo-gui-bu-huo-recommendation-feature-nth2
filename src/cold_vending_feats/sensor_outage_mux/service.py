"""Three-tier probe outage fallback mux and physical/statistical OOD spike rejection."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .contracts import (
    OutagePolicyConfig,
    PeerProbeSample,
    ProbeResolutionResult,
    StoreBaselineRecord,
)


class SensorOutageMux:
    """Arbitrates primary probe OOD rejection and Tier-1/2/3 environmental fallback."""

    def __init__(
        self,
        policy: OutagePolicyConfig,
        store_baselines: Mapping[str, StoreBaselineRecord] | None = None,
        peer_groups: Mapping[str, Sequence[PeerProbeSample]] | None = None,
    ) -> None:
        self._policy = policy
        self._store_baselines: dict[str, StoreBaselineRecord] = dict(store_baselines or {})
        self._peer_groups: dict[str, tuple[PeerProbeSample, ...]] = {
            k: tuple(v) for k, v in (peer_groups or {}).items()
        }
        self._peer_aggregate_cache: dict[str, tuple[float, float, int]] = {}
        self._invalidation_count = 0

    @classmethod
    def from_baseline_dict(
        cls,
        policy: OutagePolicyConfig,
        raw_baselines: Mapping[str, Any],
    ) -> "SensorOutageMux":
        stores: dict[str, StoreBaselineRecord] = {}
        for sid, row in (raw_baselines.get("store_baselines") or {}).items():
            stores[str(sid)] = StoreBaselineRecord(
                store_id=str(sid),
                zone_type=str(row.get("zone_type", "chilled_fresh_0_4c")),
                baseline_temp_c=float(row.get("baseline_temp_c", 2.5)),
                temp_std_c=max(0.1, float(row.get("temp_std_c", 0.75))),
                baseline_humidity_pct=float(row.get("baseline_humidity_pct", 60.0)),
                baseline_door_open_hr=float(row.get("baseline_door_open_hr", 8.0)),
                baseline_fill_ratio=float(row.get("baseline_fill_ratio", 0.6)),
            )

        peers: dict[str, list[PeerProbeSample]] = {}
        for gkey, gval in (raw_baselines.get("peer_groups") or {}).items():
            samples: list[PeerProbeSample] = []
            for p in gval.get("peers") or []:
                samples.append(
                    PeerProbeSample(
                        cabinet_id=str(p["cabinet_id"]),
                        temp_c=float(p["temp_c"]),
                        humidity_pct=float(p["humidity_pct"]),
                        fresh=bool(p.get("fresh", True)),
                    )
                )
            peers[str(gkey)] = samples
        return cls(policy=policy, store_baselines=stores, peer_groups=peers)

    @property
    def active_config_hash(self) -> str:
        return self._policy.config_hash

    @property
    def peer_cache_size(self) -> int:
        return len(self._peer_aggregate_cache)

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_for_policy(self, new_policy: OutagePolicyConfig) -> int:
        """Clear cached peer group averages and bind updated OOD bounds on schema switch."""
        cleared = len(self._peer_aggregate_cache)
        self._peer_aggregate_cache.clear()
        self._policy = new_policy
        self._invalidation_count += 1
        return cleared

    def _is_temp_valid(
        self,
        temp_c: float | None,
        zone_type: str,
        store_baseline: StoreBaselineRecord | None,
    ) -> tuple[bool, str | None]:
        if temp_c is None or not math.isfinite(temp_c):
            return False, "PRIMARY_TEMP_MISSING"
        bounds = self._policy.temp_ood_bounds_c.get(zone_type) or (-35.0, 25.0)
        if temp_c < bounds[0] or temp_c > bounds[1]:
            return False, "OOD_PROBE_SPIKE"
        if store_baseline is not None:
            z = abs(temp_c - store_baseline.baseline_temp_c) / max(store_baseline.temp_std_c, 0.25)
            if z > self._policy.probe_zscore_ood_limit:
                return False, "OOD_ZSCORE_EXCEEDED"
        return True, None

    def _is_humidity_valid(self, humidity_pct: float | None) -> tuple[bool, str | None]:
        if humidity_pct is None or not math.isfinite(humidity_pct):
            return False, "PRIMARY_HUMIDITY_MISSING"
        low, high = self._policy.humidity_ood_bounds_pct
        if humidity_pct < low or humidity_pct > high:
            return False, "OOD_HUMIDITY_SPIKE"
        return True, None

    def _resolve_peer_group(
        self,
        cabinet_id: str,
        zone_key: str,
        cabinet_model: str,
        zone_type: str,
        store_baseline: StoreBaselineRecord | None,
    ) -> tuple[float, float, int, bool] | None:
        group_key = f"{zone_key}::{cabinet_model}"
        cache_key = f"{self._policy.config_hash}:{group_key}:{cabinet_id}"
        cached = self._peer_aggregate_cache.get(cache_key)
        if cached is not None:
            return cached[0], cached[1], cached[2], True

        peers = self._peer_groups.get(group_key) or ()
        valid_temps: list[float] = []
        valid_hums: list[float] = []
        for peer in peers:
            if peer.cabinet_id == cabinet_id or not peer.fresh:
                continue
            t_ok, _ = self._is_temp_valid(peer.temp_c, zone_type, store_baseline)
            h_ok, _ = self._is_humidity_valid(peer.humidity_pct)
            if t_ok and h_ok:
                valid_temps.append(peer.temp_c)
                valid_hums.append(peer.humidity_pct)
        if not valid_temps:
            return None
        agg = (
            round(sum(valid_temps) / len(valid_temps), 6),
            round(sum(valid_hums) / len(valid_hums), 6),
            len(valid_temps),
        )
        self._peer_aggregate_cache[cache_key] = agg
        return agg[0], agg[1], agg[2], False

    def resolve_probe(
        self,
        cabinet_id: str,
        store_id: str,
        zone_key: str,
        cabinet_model: str,
        zone_type: str,
        primary_temp_c: float | None,
        primary_humidity_pct: float | None,
        event_epoch_sec: float,
        cutoff_epoch_sec: float,
    ) -> ProbeResolutionResult:
        """Resolve temperature and humidity with OOD gating and three-tier fallback."""
        store_baseline = self._store_baselines.get(store_id)
        reasons: list[str] = []
        ood_rejected = False

        age_sec = cutoff_epoch_sec - event_epoch_sec
        is_stale = age_sec > self._policy.max_probe_staleness_sec
        if is_stale:
            reasons.append("STALE_PROBE_READING")

        t_ok, t_reason = self._is_temp_valid(primary_temp_c, zone_type, store_baseline)
        h_ok, h_reason = self._is_humidity_valid(primary_humidity_pct)
        if t_reason:
            reasons.append(t_reason)
            if t_reason.startswith("OOD_"):
                ood_rejected = True
        if h_reason:
            reasons.append(h_reason)
            if h_reason.startswith("OOD_"):
                ood_rejected = True

        # Tier 1: Primary probe (both fresh and valid)
        if not is_stale and t_ok and h_ok:
            return ProbeResolutionResult(
                cabinet_id=cabinet_id,
                store_id=store_id,
                config_hash=self._policy.config_hash,
                resolved_temp_c=round(float(primary_temp_c), 6),
                resolved_humidity_pct=round(float(primary_humidity_pct), 6),
                fallback_tier=1,
                tier_label="tier1_primary",
                confidence=self._policy.tier1_confidence,
                ood_rejected=False,
                reason_codes=("PRIMARY_HEALTHY",),
                peer_sample_count=0,
                peer_cache_hit=False,
            )

        # Tier 2: Same-zone & same-model peer cabinet average
        peer_agg = self._resolve_peer_group(
            cabinet_id=cabinet_id,
            zone_key=zone_key,
            cabinet_model=cabinet_model,
            zone_type=zone_type,
            store_baseline=store_baseline,
        )
        if peer_agg is not None:
            peer_temp, peer_hum, peer_count, cache_hit = peer_agg
            reasons.append("TIER2_PEER_FALLBACK")
            return ProbeResolutionResult(
                cabinet_id=cabinet_id,
                store_id=store_id,
                config_hash=self._policy.config_hash,
                resolved_temp_c=peer_temp,
                resolved_humidity_pct=peer_hum,
                fallback_tier=2,
                tier_label="tier2_zone_peer",
                confidence=self._policy.tier2_confidence,
                ood_rejected=ood_rejected,
                reason_codes=tuple(dict.fromkeys(reasons)),
                peer_sample_count=peer_count,
                peer_cache_hit=cache_hit,
            )

        # Tier 3: Store quiet baseline
        if store_baseline is not None:
            reasons.append("TIER3_STORE_BASELINE")
            return ProbeResolutionResult(
                cabinet_id=cabinet_id,
                store_id=store_id,
                config_hash=self._policy.config_hash,
                resolved_temp_c=round(store_baseline.baseline_temp_c, 6),
                resolved_humidity_pct=round(store_baseline.baseline_humidity_pct, 6),
                fallback_tier=3,
                tier_label="tier3_store_baseline",
                confidence=self._policy.tier3_confidence,
                ood_rejected=ood_rejected,
                reason_codes=tuple(dict.fromkeys(reasons)),
                peer_sample_count=0,
                peer_cache_hit=False,
            )

        # Tier 0 / Unavailable: OOD or missing across all fallback tiers
        reasons.append("UNAVAILABLE_OOD_REJECT")
        return ProbeResolutionResult(
            cabinet_id=cabinet_id,
            store_id=store_id,
            config_hash=self._policy.config_hash,
            resolved_temp_c=None,
            resolved_humidity_pct=None,
            fallback_tier=0,
            tier_label="unavailable",
            confidence=0.0,
            ood_rejected=True,
            reason_codes=tuple(dict.fromkeys(reasons)),
            peer_sample_count=0,
            peer_cache_hit=False,
        )
