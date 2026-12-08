"""Public contracts for probe_schema_bridge."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SchemaBridgePolicy:
    """Active version-bound schema conversion and binning policy."""

    schema_gen: str
    config_hash: str
    temp_bin_edges_c: tuple[float, ...]
    door_freq_bin_edges_per_hr: tuple[float, ...]
    default_humidity_pct: float = 60.0

    def __post_init__(self) -> None:
        if len(self.temp_bin_edges_c) < 2:
            raise ValueError("temp_bin_edges_c requires at least two boundary edges")
        if len(self.door_freq_bin_edges_per_hr) < 2:
            raise ValueError("door_freq_bin_edges_per_hr requires at least two boundary edges")


@dataclass(frozen=True)
class BridgedProbeFeatures:
    """Canonical v3-aligned telemetry feature view produced from v1/v2/v3 inputs."""

    cabinet_id: str
    source_schema_gen: str
    target_schema_gen: str
    config_hash: str
    zone_temp_c: float | None
    zone_humidity_pct: float | None
    door_open_freq_hr: float | None
    temp_bin_idx: int
    door_freq_bin_idx: int
    mean_fill_ratio: float
    total_sales_2h: float
    cache_hit: bool = False
    migration_notes: tuple[str, ...] = field(default_factory=tuple)


def assign_half_open_bin(value: float | None, edges: tuple[float, ...]) -> int:
    """Assign value into half-open bins [edge_i, edge_{i+1}); returns -1 for missing."""
    if value is None:
        return -1
    if value < edges[0]:
        return 0
    for idx in range(len(edges) - 1):
        if edges[idx] <= value < edges[idx + 1]:
            return idx
    return len(edges) - 2
