"""Public contracts for thermal_stress_rank.

热应力补货排序的数据契约：
- ``ThermalStressConfig`` 绑定策略 config_hash 的阈值与权重；
- ``CabinetThermalWindow`` 为单柜开门后读数窗口的归一化中间态；
- ``CabinetThermalStress`` 为单柜热应力结果（含逐段超温积分明细，供门店核对）；
- ``RestockRanking`` 为门店级补货先后排序结果与数据质量门结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field


# 数据质量原因码（与 docs/SPEC.md 原因码表保持同一命名风格）
QUALITY_OK = "THERMAL_WINDOW_OK"
QUALITY_OUT_OF_ORDER = "OUT_OF_ORDER_EVENTS"
QUALITY_READING_GAP = "READING_GAP_EXCEEDED"
QUALITY_SPARSE_WINDOW = "WINDOW_COVERAGE_INSUFFICIENT"
QUALITY_NO_DOOR_ANCHOR = "DOOR_OPEN_ANCHOR_MISSING"
QUALITY_TEMP_UNRESOLVED = "TEMP_READING_UNRESOLVED"
QUALITY_INSUFFICIENT = "DATA_QUALITY_INSUFFICIENT"


@dataclass(frozen=True)
class ThermalStressConfig:
    """Policy-bound thresholds and weights for post-door-open thermal stress."""

    config_hash: str
    # 温区目标温度（°C），超过该温度的读数计入超温积分
    zone_target_temp_c: dict[str, float] = field(default_factory=dict)
    default_target_temp_c: float = 2.5
    # 相邻读数最大允许间隔（秒），超过即判定读数断档
    max_reading_gap_sec: float = 300.0
    # 窗口覆盖率下限：有效读数覆盖时长 / 观测窗口时长
    min_window_coverage: float = 0.7
    # 忙时快速返回允许的最少有效读点数（低于则拒排序）
    min_valid_readings: int = 3
    # 热应力权重：超温积分项与门磁频次项
    overtemperature_weight: float = 1.0
    door_freq_weight: float = 0.12
    # 忙时判定阈值（次/小时），超过即视为忙时窗口
    busy_hour_door_freq_hr: float = 15.0

    def __post_init__(self) -> None:
        if self.max_reading_gap_sec <= 0.0:
            raise ValueError("max_reading_gap_sec must be positive")
        if not 0.0 < self.min_window_coverage <= 1.0:
            raise ValueError("min_window_coverage must lie within (0.0, 1.0]")
        if self.min_valid_readings < 1:
            raise ValueError("min_valid_readings must be >= 1")
        if self.overtemperature_weight < 0.0 or self.door_freq_weight < 0.0:
            raise ValueError("stress weights must be non-negative")


@dataclass(frozen=True)
class ThermalReading:
    """One normalized post-door-open cabinet temperature reading."""

    event_epoch_sec: float
    temp_c: float | None
    door_open_freq_hr: float | None
    resolved: bool
    reason_code: str = ""


@dataclass(frozen=True)
class OverTempSegment:
    """A contiguous over-temperature interval [start_ts, end_ts) used for stress integration."""

    start_epoch_sec: float
    end_epoch_sec: float
    duration_sec: float
    peak_temp_c: float
    excess_temp_c: float  # peak_temp_c - target_temp_c
    integrated_excess_c_sec: float


@dataclass(frozen=True)
class CabinetThermalWindow:
    """Normalized reading window for one cabinet starting at its door-open anchor."""

    cabinet_id: str
    store_id: str
    zone_type: str
    door_open_epoch_sec: float | None
    cutoff_epoch_sec: float
    target_temp_c: float
    readings: tuple[ThermalReading, ...]
    sorted_readings: tuple[ThermalReading, ...]
    out_of_order_count: int
    max_gap_sec: float
    gap_count: int
    coverage_ratio: float
    quality_codes: tuple[str, ...]


@dataclass(frozen=True)
class CabinetThermalStress:
    """Per-cabinet thermal stress result with auditable integration details."""

    cabinet_id: str
    store_id: str
    zone_type: str
    config_hash: str
    door_open_epoch_sec: float | None
    target_temp_c: float
    window_span_sec: float
    valid_reading_count: int
    # 柜温回落到目标温度之前的持续超温全部计入积分
    overtemp_segments: tuple[OverTempSegment, ...]
    integrated_overtemp_c_sec: float
    peak_temp_c: float | None
    max_excess_temp_c: float
    door_open_freq_hr: float | None
    door_stress_component: float
    overtemperature_stress_component: float
    thermal_stress_score: float
    busy_hour_window: bool
    rankable: bool
    quality_codes: tuple[str, ...]
    cache_hit: bool = False


@dataclass(frozen=True)
class RestockRankingEntry:
    """One ranked cabinet in the store-level restock priority list."""

    rank: int
    cabinet_id: str
    store_id: str
    thermal_stress_score: float
    restock_urgency_score: float
    rankable: bool
    busy_hour_window: bool
    quality_codes: tuple[str, ...]


@dataclass(frozen=True)
class RestockRanking:
    """Store-level restock ordering plus the data-quality gate verdict."""

    store_id: str
    config_hash: str
    cutoff_epoch_sec: float
    ranking: tuple[RestockRankingEntry, ...]
    rankable_cabinet_count: int
    rejected_cabinet_count: int
    busy_hour_response: bool
    quality_gate_passed: bool
    quality_codes: tuple[str, ...]
    cache_hit: bool = False
