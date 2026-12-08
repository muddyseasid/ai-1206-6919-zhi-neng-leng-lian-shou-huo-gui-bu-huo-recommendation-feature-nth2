"""Public contracts for restock_batch_pack."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CabinetShelfInput:
    """Single cabinet feature payload with variable-length shelf rows."""

    cabinet_id: str
    shelf_rows: tuple[tuple[float, ...], ...]
    slot_urgency_logits: tuple[float, ...]
    probe_confidence: float
    temp_deviation_c: float
    # 开门后热应力分（thermal_stress_rank 产出）；缺省 0.0 保持历史行为
    thermal_stress_score: float = 0.0
    thermal_stress_weight: float = 0.18

    def __post_init__(self) -> None:
        if len(self.shelf_rows) != len(self.slot_urgency_logits):
            raise ValueError("shelf_rows length must match slot_urgency_logits length")


@dataclass(frozen=True)
class PackedRestockBatch:
    """Padded batch tensor representation with per-cabinet masked pooling outputs."""

    batch_size: int
    max_slots: int
    feature_dim: int
    cabinet_ids: tuple[str, ...]
    padded_features: tuple[tuple[tuple[float, ...], ...], ...]
    shelf_mask: tuple[tuple[int, ...], ...]
    slot_attention_weights: tuple[tuple[float, ...], ...]
    pooled_cabinet_vectors: tuple[tuple[float, ...], ...]
    cabinet_urgency_scores: tuple[float, ...]
    diagnostic_codes: tuple[str, ...] = field(default_factory=tuple)


def masked_shifted_softmax(
    logits: tuple[float, ...],
    mask: tuple[int, ...],
) -> tuple[float, ...]:
    """Compute numerically stable softmax strictly over valid masked slots (0 on padded)."""
    if len(logits) != len(mask):
        raise ValueError("logits and mask must have identical length")
    valid_vals = [float(val) for val, m in zip(logits, mask) if m == 1]
    if not valid_vals:
        return tuple(0.0 for _ in logits)
    peak = max(valid_vals)
    import math
    exps = [math.exp(float(val) - peak) if m == 1 else 0.0 for val, m in zip(logits, mask)]
    denom = sum(exps)
    if denom <= 0.0:
        return tuple(0.0 for _ in logits)
    return tuple(val / denom if m == 1 else 0.0 for val, m in zip(exps, mask))
