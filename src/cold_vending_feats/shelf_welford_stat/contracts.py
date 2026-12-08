"""Public contracts for shelf_welford_stat."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class WelfordChannelSummary:
    """Summary statistics computed in a single Welford pass for one channel."""

    channel_name: str
    count: int
    mean: float
    m2: float
    variance: float
    stddev: float
    is_zero_variance: bool
    diagnostic_code: str


@dataclass(frozen=True)
class StandardizedShelfVector:
    """Standardized shelf channel values along with per-channel diagnostics."""

    cabinet_id: str
    channel_names: tuple[str, ...]
    standardized_matrix: tuple[tuple[float, ...], ...]
    channel_summaries: tuple[WelfordChannelSummary, ...]
    zero_variance_channels: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class WelfordNormConfig:
    """Numerical guardrails for online variance normalization."""

    eps: float = 1e-8
    zero_var_tol: float = 1e-12
    ddof: int = 0
    clip_z: float | None = 8.0

    def __post_init__(self) -> None:
        if self.eps <= 0.0:
            raise ValueError("eps must be positive")
        if self.zero_var_tol < 0.0:
            raise ValueError("zero_var_tol must be non-negative")
        if self.ddof not in (0, 1):
            raise ValueError("ddof must be 0 or 1")
