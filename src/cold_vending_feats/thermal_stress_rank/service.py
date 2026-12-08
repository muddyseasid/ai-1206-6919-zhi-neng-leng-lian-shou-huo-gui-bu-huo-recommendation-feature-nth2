"""Post-door-open thermal stress integration and restock priority ranking.

设计要点（对应用户需求）：

1. 门店按开门后的热应力排补货先后：以每柜首个开门信号（门磁频次 > 0）为锚点，
   对锚点之后、cutoff 之前的全部温度读数做时间序列超温积分；柜温回落到目标温度
   之前的持续超温整段计入应力，忙时窗口即使读数尚未回落也照常及时返回应力结果。
2. 乱序事件 / 读数断档质量门：统计逆序读点数、相邻读点最大间隔与窗口覆盖率，
   质量不足的批次仍返回应力快照，但 ``rankable=False`` 且携带
   ``DATA_QUALITY_INSUFFICIENT``，不参与照常排序。
3. 门磁频次是热应力的显式因子：只改门磁频次，热应力分与补货分必然变化。
4. 内容寻址缓存：缓存键覆盖窗口内全部读点（含货道销量摘要），同一时刻销量更正后
   旧键失效，销量特征与补货分自动重算。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from typing import Any, Mapping, Sequence

from ..cabinet_stream_guard import GuardedTelemetryRecord
from .contracts import (
    CabinetThermalStress,
    CabinetThermalWindow,
    OverTempSegment,
    QUALITY_INSUFFICIENT,
    QUALITY_NO_DOOR_ANCHOR,
    QUALITY_OK,
    QUALITY_OUT_OF_ORDER,
    QUALITY_READING_GAP,
    QUALITY_SPARSE_WINDOW,
    QUALITY_TEMP_UNRESOLVED,
    RestockRanking,
    RestockRankingEntry,
    ThermalReading,
    ThermalStressConfig,
)


def build_thermal_stress_config(
    policy_payload: Mapping[str, Any],
    config_hash: str,
) -> ThermalStressConfig:
    """Construct thermal stress config from a vault policy payload."""
    raw_targets = policy_payload.get("zone_target_temp_c") or {}
    targets = {str(k): float(v) for k, v in raw_targets.items()}
    return ThermalStressConfig(
        config_hash=config_hash,
        zone_target_temp_c=targets,
        default_target_temp_c=float(policy_payload.get("default_target_temp_c", 2.5)),
        max_reading_gap_sec=float(policy_payload.get("max_reading_gap_sec", 300.0)),
        min_window_coverage=float(policy_payload.get("thermal_min_window_coverage", 0.7)),
        min_valid_readings=int(policy_payload.get("thermal_min_valid_readings", 3)),
        overtemperature_weight=float(policy_payload.get("thermal_overtemp_weight", 1.0)),
        door_freq_weight=float(policy_payload.get("thermal_door_freq_weight", 0.12)),
        busy_hour_door_freq_hr=float(policy_payload.get("busy_hour_door_freq_hr", 15.0)),
    )


class ThermalStressRankService:
    """Computes door-anchored thermal stress and store-level restock ranking."""

    def __init__(self, config: ThermalStressConfig) -> None:
        self._config = config
        self._stress_cache: dict[str, CabinetThermalStress] = {}
        self._ranking_cache: dict[str, RestockRanking] = {}
        self._invalidation_count = 0

    # ------------------------------------------------------------------ config
    @property
    def config(self) -> ThermalStressConfig:
        return self._config

    @property
    def active_config_hash(self) -> str:
        return self._config.config_hash

    @property
    def stress_cache_size(self) -> int:
        return len(self._stress_cache)

    @property
    def ranking_cache_size(self) -> int:
        return len(self._ranking_cache)

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_for_policy(self, new_config: ThermalStressConfig) -> int:
        """Drop all stress/ranking caches when the policy config_hash changes."""
        cleared = len(self._stress_cache) + len(self._ranking_cache)
        self._stress_cache.clear()
        self._ranking_cache.clear()
        self._config = new_config
        self._invalidation_count += 1
        return cleared

    # ------------------------------------------------------------- window build
    def _build_window(
        self,
        cabinet_id: str,
        records: Sequence[GuardedTelemetryRecord],
        resolved_temps: Mapping[int, float | None],
    ) -> CabinetThermalWindow:
        """Assemble and quality-check the post-door-open reading window for one cabinet."""
        cutoff = max((rec.cutoff_epoch_sec for rec in records), default=0.0)
        # records 保留原始上报顺序（乱序检测依赖该顺序），另存时间排序视图
        raw_ordered = list(records)
        time_ordered = sorted(raw_ordered, key=lambda rec: rec.event_epoch_sec)

        # 开门锚点：时间序中首个门磁频次严格大于 0 的读点
        anchor = next(
            (rec.event_epoch_sec for rec in time_ordered if (rec.raw_door_signal or 0.0) > 0.0),
            None,
        )
        # 窗口内容保留原始上报顺序，使乱序事件可被检出
        window_records = (
            [rec for rec in raw_ordered if rec.event_epoch_sec >= anchor]
            if anchor is not None
            else list(raw_ordered)
        )

        readings: list[ThermalReading] = []
        unresolved = 0
        for rec in window_records:
            temp_c = resolved_temps.get(id(rec))
            ok = temp_c is not None
            if not ok:
                unresolved += 1
            readings.append(
                ThermalReading(
                    event_epoch_sec=rec.event_epoch_sec,
                    temp_c=temp_c,
                    door_open_freq_hr=rec.raw_door_signal,
                    resolved=ok,
                    reason_code="" if ok else QUALITY_TEMP_UNRESOLVED,
                )
            )

        # 乱序判定：原始上报顺序相对时间排序的错位读点数
        raw_ts = [rec.event_epoch_sec for rec in window_records]
        sorted_ts = sorted(raw_ts)
        out_of_order = sum(1 for i in range(len(raw_ts)) if raw_ts[i] != sorted_ts[i])

        valid_readings = [r for r in readings if r.resolved]
        gap_count = 0
        max_gap = 0.0
        coverage = 0.0
        if valid_readings:
            for prev, nxt in zip(valid_readings, valid_readings[1:]):
                gap = nxt.event_epoch_sec - prev.event_epoch_sec
                if gap > max_gap:
                    max_gap = gap
                if gap > self._config.max_reading_gap_sec:
                    gap_count += 1
            span = max(
                valid_readings[-1].event_epoch_sec - valid_readings[0].event_epoch_sec,
                0.0,
            )
            if span <= 0.0:
                # 单点窗口：无法从间隔推断覆盖率，按半格有效覆盖处理
                coverage = self._config.min_window_coverage
            else:
                # 覆盖率 = 有效读点实际覆盖时长 / 观测窗口总跨度；
                # 断档区间按缺口时长从覆盖中扣减，断档越大覆盖率越低
                gap_penalty = sum(
                    max(
                        0.0,
                        (nxt.event_epoch_sec - prev.event_epoch_sec)
                        - self._config.max_reading_gap_sec,
                    )
                    for prev, nxt in zip(valid_readings, valid_readings[1:])
                )
                coverage = min(1.0, max(0.0, (span - gap_penalty) / span))

        quality: list[str] = []
        if anchor is None:
            quality.append(QUALITY_NO_DOOR_ANCHOR)
        if out_of_order > 0:
            quality.append(QUALITY_OUT_OF_ORDER)
        if gap_count > 0:
            quality.append(QUALITY_READING_GAP)
        if not valid_readings or coverage < self._config.min_window_coverage:
            quality.append(QUALITY_SPARSE_WINDOW)
        if unresolved > 0:
            quality.append(QUALITY_TEMP_UNRESOLVED)
        if not quality:
            quality.append(QUALITY_OK)

        zone_type = window_records[0].zone_type if window_records else ""
        store_id = window_records[0].store_id if window_records else "ST-UNKNOWN"
        target = self._config.zone_target_temp_c.get(
            zone_type, self._config.default_target_temp_c
        )
        return CabinetThermalWindow(
            cabinet_id=cabinet_id,
            store_id=store_id,
            zone_type=zone_type,
            door_open_epoch_sec=anchor,
            cutoff_epoch_sec=cutoff,
            target_temp_c=target,
            readings=tuple(readings),
            sorted_readings=tuple(sorted(readings, key=lambda r: r.event_epoch_sec)),
            out_of_order_count=out_of_order,
            max_gap_sec=max_gap,
            gap_count=gap_count,
            coverage_ratio=round(coverage, 6),
            quality_codes=tuple(quality),
        )

    # ------------------------------------------------------------- integration
    def _integrate_overtemp(
        self,
        window: CabinetThermalWindow,
    ) -> tuple[tuple[OverTempSegment, ...], float, float | None, float, float]:
        """Trapz-integrate every contiguous over-temperature interval until temp falls back.

        采用梯形积分：对相邻有效读点 (t0, T0) -> (t1, T1)，仅当区间存在超温时
        按超温面积累计；柜温回落到目标温度之前的持续超温整段计入，忙时窗口在
        cutoff 处截断但已观测超温不丢失。
        """
        valid = window.sorted_readings
        target = window.target_temp_c
        segments: list[OverTempSegment] = []
        total_integral = 0.0
        peak: float | None = None
        max_excess = 0.0

        seg_start: float | None = None
        seg_peak = target
        seg_integral = 0.0

        def _close(end_ts: float) -> None:
            nonlocal seg_start, seg_peak, seg_integral
            if seg_start is None:
                return
            if end_ts > seg_start and seg_peak > target:
                segments.append(
                    OverTempSegment(
                        start_epoch_sec=seg_start,
                        end_epoch_sec=end_ts,
                        duration_sec=round(end_ts - seg_start, 6),
                        peak_temp_c=round(seg_peak, 6),
                        excess_temp_c=round(seg_peak - target, 6),
                        integrated_excess_c_sec=round(seg_integral, 6),
                    )
                )
            seg_start = None
            seg_peak = target
            seg_integral = 0.0

        for idx, reading in enumerate(valid):
            if reading.temp_c is None:
                continue
            temp_c = float(reading.temp_c)
            if peak is None or temp_c > peak:
                peak = temp_c
            if temp_c - target > max_excess:
                max_excess = temp_c - target

            if idx == 0:
                if temp_c > target:
                    seg_start = reading.event_epoch_sec
                    seg_peak = temp_c
                continue

            prev = valid[idx - 1]
            if prev.temp_c is None:
                if temp_c > target:
                    seg_start = reading.event_epoch_sec
                    seg_peak = temp_c
                continue

            dt = reading.event_epoch_sec - prev.event_epoch_sec
            e0 = max(prev.temp_c - target, 0.0)
            e1 = max(temp_c - target, 0.0)
            if e0 > 0.0 or e1 > 0.0:
                if seg_start is None:
                    seg_start = prev.event_epoch_sec
                    seg_peak = max(seg_peak, float(prev.temp_c))
                area = 0.5 * (e0 + e1) * dt
                seg_integral += area
                total_integral += area
                seg_peak = max(seg_peak, temp_c)
            else:
                _close(reading.event_epoch_sec)

        # 忙时及时返回：窗口结束时仍未回落的超温段在 cutoff/最后读点处截断保留
        last_ts = valid[-1].event_epoch_sec if valid else window.cutoff_epoch_sec
        _close(last_ts)
        return (
            tuple(segments),
            round(total_integral, 6),
            None if peak is None else round(peak, 6),
            round(max(max_excess, 0.0), 6),
        )

    def _is_rankable(self, window: CabinetThermalWindow) -> tuple[bool, str | None]:
        valid_count = sum(1 for r in window.sorted_readings if r.resolved)
        if valid_count < self._config.min_valid_readings:
            return False, QUALITY_SPARSE_WINDOW
        if QUALITY_OUT_OF_ORDER in window.quality_codes:
            return False, QUALITY_OUT_OF_ORDER
        if QUALITY_READING_GAP in window.quality_codes:
            return False, QUALITY_READING_GAP
        if QUALITY_SPARSE_WINDOW in window.quality_codes:
            return False, QUALITY_SPARSE_WINDOW
        return True, None

    # ------------------------------------------------------------------ public
    def _stress_cache_key(
        self,
        cabinet_id: str,
        window: CabinetThermalWindow,
        sales_fingerprint: str,
    ) -> str:
        canonical = json.dumps(
            {
                "config_hash": self._config.config_hash,
                "cabinet_id": cabinet_id,
                "anchor": window.door_open_epoch_sec,
                "cutoff": window.cutoff_epoch_sec,
                "target": window.target_temp_c,
                "readings": [
                    [r.event_epoch_sec, r.temp_c, r.door_open_freq_hr, r.resolved]
                    for r in window.readings
                ],
                "sales": sales_fingerprint,
            },
            sort_keys=True,
            ensure_ascii=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def compute_cabinet_stress(
        self,
        cabinet_id: str,
        records: Sequence[GuardedTelemetryRecord],
        resolved_temps: Mapping[int, float | None],
        sales_fingerprint: str = "",
    ) -> CabinetThermalStress:
        """Compute (or content-addressed-cache) thermal stress for one cabinet."""
        window = self._build_window(cabinet_id, records, resolved_temps)
        key = self._stress_cache_key(cabinet_id, window, sales_fingerprint)
        cached = self._stress_cache.get(key)
        if cached is not None and cached.config_hash == self._config.config_hash:
            return dataclasses.replace(cached, cache_hit=True)

        segments, integral, peak, max_excess = self._integrate_overtemp(window)
        valid_readings = [r for r in window.sorted_readings if r.resolved]
        window_span = (
            valid_readings[-1].event_epoch_sec - valid_readings[0].event_epoch_sec
            if valid_readings
            else 0.0
        )

        # 门磁因子：取窗口内最大门磁频次（忙时开门最密集时刻代表门店热应激强度）
        door_freq = None
        for r in window.readings:
            if r.door_open_freq_hr is not None:
                if door_freq is None:
                    door_freq = r.door_open_freq_hr
                else:
                    door_freq = max(door_freq, r.door_open_freq_hr)
        door_component = (door_freq or 0.0) * self._config.door_freq_weight
        overtemp_component = integral * self._config.overtemperature_weight
        stress = round(overtemp_component + door_component, 8)
        busy = door_freq is not None and door_freq >= self._config.busy_hour_door_freq_hr

        rankable, blocking_code = self._is_rankable(window)
        quality = list(window.quality_codes)
        if not rankable:
            if blocking_code is not None and blocking_code not in quality:
                quality.append(blocking_code)
            quality.append(QUALITY_INSUFFICIENT)

        result = CabinetThermalStress(
            cabinet_id=cabinet_id,
            store_id=window.store_id,
            zone_type=window.zone_type,
            config_hash=self._config.config_hash,
            door_open_epoch_sec=window.door_open_epoch_sec,
            target_temp_c=window.target_temp_c,
            window_span_sec=round(window_span, 6),
            valid_reading_count=len(valid_readings),
            overtemp_segments=segments,
            integrated_overtemp_c_sec=integral,
            peak_temp_c=peak,
            max_excess_temp_c=max_excess,
            door_open_freq_hr=door_freq,
            door_stress_component=round(door_component, 8),
            overtemperature_stress_component=round(overtemp_component, 8),
            thermal_stress_score=stress,
            busy_hour_window=busy,
            rankable=rankable,
            quality_codes=tuple(quality),
            cache_hit=False,
        )
        self._stress_cache[key] = result
        return result

    def rank_store_restock(
        self,
        store_id: str,
        stresses: Sequence[CabinetThermalStress],
        urgency_scores: Mapping[str, float] | None = None,
        cutoff_epoch_sec: float | None = None,
    ) -> RestockRanking:
        """Rank cabinets within a store by thermal stress, keeping unrankable cabinets last."""
        urgency_scores = urgency_scores or {}
        if cutoff_epoch_sec is None:
            # 缺省回退：用各柜开门锚点的最大值，保持对直接调用方的兼容
            cutoff_epoch_sec = max(
                (item.door_open_epoch_sec or 0.0 for item in stresses),
                default=0.0,
            )

        def _sort_key(item: CabinetThermalStress) -> tuple[int, float]:
            return (0 if item.rankable else 1, -item.thermal_stress_score)

        ordered = sorted(stresses, key=_sort_key)
        entries: list[RestockRankingEntry] = []
        rankable_count = 0
        rejected = 0
        busy_any = False
        quality_union: list[str] = []
        for position, item in enumerate(ordered, start=1):
            if item.rankable:
                rankable_count += 1
            else:
                rejected += 1
            busy_any = busy_any or item.busy_hour_window
            for code in item.quality_codes:
                if code not in quality_union and code != QUALITY_OK:
                    quality_union.append(code)
            entries.append(
                RestockRankingEntry(
                    rank=position,
                    cabinet_id=item.cabinet_id,
                    store_id=item.store_id,
                    thermal_stress_score=item.thermal_stress_score,
                    restock_urgency_score=round(
                        float(urgency_scores.get(item.cabinet_id, item.thermal_stress_score)), 8
                    ),
                    rankable=item.rankable,
                    busy_hour_window=item.busy_hour_window,
                    quality_codes=item.quality_codes,
                )
            )

        gate_passed = rejected == 0 and rankable_count > 0
        if not gate_passed and QUALITY_INSUFFICIENT not in quality_union:
            quality_union.append(QUALITY_INSUFFICIENT)
        ranking = RestockRanking(
            store_id=store_id,
            config_hash=self._config.config_hash,
            cutoff_epoch_sec=cutoff_epoch_sec,
            ranking=tuple(entries),
            rankable_cabinet_count=rankable_count,
            rejected_cabinet_count=rejected,
            busy_hour_response=busy_any,
            quality_gate_passed=gate_passed,
            quality_codes=tuple(quality_union) if quality_union else (QUALITY_OK,),
        )
        ranking_key = hashlib.sha256(
            json.dumps(
                {
                    "store_id": store_id,
                    "config_hash": self._config.config_hash,
                    "ids": [e.cabinet_id for e in entries],
                    "scores": [e.thermal_stress_score for e in entries],
                    "urgency": [e.restock_urgency_score for e in entries],
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        self._ranking_cache[ranking_key] = ranking
        return ranking
