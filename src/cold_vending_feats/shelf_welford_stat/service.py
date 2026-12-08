"""Single-pass Welford online variance and robust shelf feature standardization."""

from __future__ import annotations

from decimal import Decimal, getcontext
import math
from typing import Mapping, Sequence

from .contracts import (
    StandardizedShelfVector,
    WelfordChannelSummary,
    WelfordNormConfig,
)


class OnlineWelfordAccumulator:
    """Numerically stable single-pass accumulator immune to large constant offsets."""

    def __init__(self, channel_name: str, config: WelfordNormConfig | None = None) -> None:
        self.channel_name = channel_name
        self.config = config or WelfordNormConfig()
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        x = float(value)
        if not math.isfinite(x):
            raise ValueError(f"Non-finite value in Welford channel {self.channel_name}: {value!r}")
        self.count += 1
        delta = x - self.mean
        self.mean += delta / self.count
        delta2 = x - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Sequence[float]) -> None:
        for val in values:
            self.update(val)

    def merge(self, other: "OnlineWelfordAccumulator") -> "OnlineWelfordAccumulator":
        """Combine two independent Welford accumulators using Chan's parallel formula."""
        if other.count == 0:
            return self
        if self.count == 0:
            self.count = other.count
            self.mean = other.mean
            self.m2 = other.m2
            return self
        total = self.count + other.count
        delta = other.mean - self.mean
        new_mean = self.mean + delta * (other.count / total)
        new_m2 = self.m2 + other.m2 + (delta * delta) * (self.count * other.count / total)
        self.count = total
        self.mean = new_mean
        self.m2 = new_m2
        return self

    def finalize(self) -> WelfordChannelSummary:
        if self.count == 0:
            return WelfordChannelSummary(
                channel_name=self.channel_name,
                count=0,
                mean=0.0,
                m2=0.0,
                variance=0.0,
                stddev=0.0,
                is_zero_variance=True,
                diagnostic_code="EMPTY_CHANNEL",
            )
        denom = max(1, self.count - self.config.ddof)
        raw_var = max(0.0, self.m2 / denom) if self.count > self.config.ddof else 0.0
        is_zero = raw_var <= self.config.zero_var_tol
        stddev = 0.0 if is_zero else math.sqrt(raw_var + self.config.eps)
        diag = "ZERO_VARIANCE_CHANNEL" if is_zero else "OK"
        return WelfordChannelSummary(
            channel_name=self.channel_name,
            count=self.count,
            mean=self.mean,
            m2=max(0.0, self.m2),
            variance=raw_var,
            stddev=stddev,
            is_zero_variance=is_zero,
            diagnostic_code=diag,
        )


def standardize_channel_values(
    values: Sequence[float],
    channel_name: str,
    config: WelfordNormConfig | None = None,
) -> tuple[tuple[float, ...], WelfordChannelSummary]:
    """Standardize a 1D numeric sequence safely without division-by-zero."""
    cfg = config or WelfordNormConfig()
    acc = OnlineWelfordAccumulator(channel_name, cfg)
    acc.update_many(values)
    summary = acc.finalize()
    if summary.count == 0:
        return (), summary
    if summary.is_zero_variance:
        return tuple(0.0 for _ in values), summary

    out: list[float] = []
    for raw in values:
        z = (float(raw) - summary.mean) / summary.stddev
        if cfg.clip_z is not None:
            z = max(-cfg.clip_z, min(cfg.clip_z, z))
        out.append(z)
    return tuple(out), summary


def decimal_reference_zscores(
    values: Sequence[float],
    eps: float = 1e-8,
    zero_var_tol: float = 1e-12,
) -> tuple[float, ...]:
    """High-precision Decimal reference oracle for verifying offset robustness."""
    if not values:
        return ()
    getcontext().prec = 50
    dec_vals = [Decimal(str(v)) for v in values]
    n = Decimal(len(dec_vals))
    mean = sum(dec_vals) / n
    var = sum((x - mean) ** 2 for x in dec_vals) / n
    if var <= Decimal(str(zero_var_tol)):
        return tuple(0.0 for _ in values)
    std = (var + Decimal(str(eps))).sqrt()
    return tuple(float((x - mean) / std) for x in dec_vals)


class ShelfWelfordStatService:
    """Computes stabilized z-scores across per-shelf sales, fill ratio, and thermal drift."""

    DEFAULT_CHANNELS: tuple[str, ...] = ("sales_2h", "fill_ratio", "temp_delta_c")

    def __init__(self, config: WelfordNormConfig | None = None) -> None:
        self.config = config or WelfordNormConfig()

    def standardize_cabinet_shelves(
        self,
        cabinet_id: str,
        shelf_slots: Sequence[Mapping[str, float] | object],
        channels: Sequence[str] | None = None,
    ) -> StandardizedShelfVector:
        cols = tuple(channels) if channels else self.DEFAULT_CHANNELS
        if not shelf_slots:
            empty_summaries = tuple(
                OnlineWelfordAccumulator(col, self.config).finalize() for col in cols
            )
            return StandardizedShelfVector(
                cabinet_id=cabinet_id,
                channel_names=cols,
                standardized_matrix=(),
                channel_summaries=empty_summaries,
                zero_variance_channels=cols,
            )

        raw_columns: dict[str, list[float]] = {col: [] for col in cols}
        for slot in shelf_slots:
            for col in cols:
                if isinstance(slot, Mapping):
                    if col == "fill_ratio" and "fill_ratio" not in slot:
                        cap = float(slot.get("capacity", 1.0) or 1.0)
                        stk = float(slot.get("stock_qty", 0.0) or 0.0)
                        val = max(0.0, min(1.0, stk / max(cap, 1e-9)))
                    else:
                        val = float(slot.get(col, 0.0) or 0.0)
                else:
                    val = float(getattr(slot, col, 0.0))
                raw_columns[col].append(val)

        norm_columns: list[tuple[float, ...]] = []
        summaries: list[WelfordChannelSummary] = []
        zero_cols: list[str] = []
        for col in cols:
            z_vals, summary = standardize_channel_values(raw_columns[col], col, self.config)
            norm_columns.append(z_vals)
            summaries.append(summary)
            if summary.is_zero_variance:
                zero_cols.append(col)

        row_count = len(shelf_slots)
        matrix = tuple(
            tuple(round(norm_columns[c_idx][r_idx], 8) for c_idx in range(len(cols)))
            for r_idx in range(row_count)
        )
        return StandardizedShelfVector(
            cabinet_id=cabinet_id,
            channel_names=cols,
            standardized_matrix=matrix,
            channel_summaries=tuple(summaries),
            zero_variance_channels=tuple(zero_cols),
        )
