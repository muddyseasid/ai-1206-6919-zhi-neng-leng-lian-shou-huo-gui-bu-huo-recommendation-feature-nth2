"""Batch-invariant dynamic shelf padding, mask alignment, and pooling packer."""

from __future__ import annotations

from typing import Sequence

from .contracts import (
    CabinetShelfInput,
    PackedRestockBatch,
    masked_shifted_softmax,
)


class RestockBatchPacker:
    """Packs variable-slot cabinets into aligned batches without cross-sample interference."""

    def __init__(self, pad_sentinel_value: float = 0.0) -> None:
        self.pad_sentinel_value = float(pad_sentinel_value)

    def pack_batch(
        self,
        cabinets: Sequence[CabinetShelfInput],
        pad_to_slots: int | None = None,
    ) -> PackedRestockBatch:
        """Align cabinets into (B, max_slots, D) preserving single-sample equivalence."""
        if not cabinets:
            return PackedRestockBatch(
                batch_size=0,
                max_slots=0,
                feature_dim=0,
                cabinet_ids=(),
                padded_features=(),
                shelf_mask=(),
                slot_attention_weights=(),
                pooled_cabinet_vectors=(),
                cabinet_urgency_scores=(),
                diagnostic_codes=("EMPTY_BATCH",),
            )

        inferred_max = max((len(item.shelf_rows) for item in cabinets), default=0)
        target_slots = max(inferred_max, int(pad_to_slots or 0))

        feature_dim = 0
        for item in cabinets:
            if item.shelf_rows:
                feature_dim = len(item.shelf_rows[0])
                break
        for item in cabinets:
            for row in item.shelf_rows:
                if len(row) != feature_dim:
                    raise ValueError(
                        f"Inconsistent shelf feature width in {item.cabinet_id}: "
                        f"expected {feature_dim}, got {len(row)}"
                    )

        padded_batch: list[tuple[tuple[float, ...], ...]] = []
        mask_batch: list[tuple[int, ...]] = []
        weight_batch: list[tuple[float, ...]] = []
        pooled_batch: list[tuple[float, ...]] = []
        urgency_scores: list[float] = []
        cab_ids: list[str] = []
        diags: list[str] = []

        for item in cabinets:
            cab_ids.append(item.cabinet_id)
            valid_len = len(item.shelf_rows)
            pad_len = max(0, target_slots - valid_len)

            if valid_len == 0:
                diags.append(f"EMPTY_SHELVES:{item.cabinet_id}")

            # Zero out padded positions explicitly; never leak pad_sentinel_value into valid math
            pad_row = tuple(self.pad_sentinel_value for _ in range(feature_dim))
            padded_rows = tuple(
                tuple(float(v) for v in row) for row in item.shelf_rows
            ) + tuple(pad_row for _ in range(pad_len))

            mask = tuple([1] * valid_len + [0] * pad_len)
            padded_logits = tuple(float(v) for v in item.slot_urgency_logits) + tuple(
                -1e9 for _ in range(pad_len)
            )
            weights = masked_shifted_softmax(padded_logits, mask)

            # Row-isolated weighted pooling strictly across masked valid slots
            pooled = [0.0 for _ in range(feature_dim)]
            for slot_idx in range(target_slots):
                if mask[slot_idx] == 0:
                    continue
                w = weights[slot_idx]
                row = padded_rows[slot_idx]
                for dim_idx in range(feature_dim):
                    pooled[dim_idx] += w * row[dim_idx]

            # Per-cabinet urgency score depends strictly on its own valid masked slots
            if valid_len == 0:
                cab_urgency = 0.0
            else:
                weighted_logit = sum(
                    weights[i] * padded_logits[i]
                    for i in range(target_slots)
                    if mask[i] == 1
                )
                thermal_penalty = 0.12 * abs(float(item.temp_deviation_c))
                # 开门后热应力（含超温积分与门磁频次项）直接抬升补货优先级；
                # 门磁频次变化经 thermal_stress_score 传导，补货分随之变化。
                stress_penalty = (
                    float(item.thermal_stress_weight) * float(item.thermal_stress_score)
                )
                cab_urgency = round(
                    (weighted_logit + thermal_penalty + stress_penalty)
                    * max(0.25, float(item.probe_confidence)),
                    8,
                )

            padded_batch.append(padded_rows)
            mask_batch.append(mask)
            weight_batch.append(tuple(round(w, 8) for w in weights))
            pooled_batch.append(tuple(round(x, 8) for x in pooled))
            urgency_scores.append(cab_urgency)

        return PackedRestockBatch(
            batch_size=len(cabinets),
            max_slots=target_slots,
            feature_dim=feature_dim,
            cabinet_ids=tuple(cab_ids),
            padded_features=tuple(padded_batch),
            shelf_mask=tuple(mask_batch),
            slot_attention_weights=tuple(weight_batch),
            pooled_cabinet_vectors=tuple(pooled_batch),
            cabinet_urgency_scores=tuple(urgency_scores),
            diagnostic_codes=tuple(diags) if diags else ("BATCH_ALIGNED_OK",),
        )

    def max_single_vs_batch_diff(
        self,
        cabinets: Sequence[CabinetShelfInput],
    ) -> float:
        """Compare pooled vectors & weights between batch=1 runs and combined mini-batch."""
        if not cabinets:
            return 0.0
        combined = self.pack_batch(cabinets)
        max_diff = 0.0
        for idx, cab in enumerate(cabinets):
            single = self.pack_batch([cab])
            for d_idx in range(combined.feature_dim):
                diff = abs(
                    combined.pooled_cabinet_vectors[idx][d_idx]
                    - single.pooled_cabinet_vectors[0][d_idx]
                )
                if diff > max_diff:
                    max_diff = diff
            valid_slots = len(cab.shelf_rows)
            for s_idx in range(valid_slots):
                w_diff = abs(
                    combined.slot_attention_weights[idx][s_idx]
                    - single.slot_attention_weights[0][s_idx]
                )
                if w_diff > max_diff:
                    max_diff = w_diff
            u_diff = abs(
                combined.cabinet_urgency_scores[idx] - single.cabinet_urgency_scores[0]
            )
            if u_diff > max_diff:
                max_diff = u_diff
        return max_diff
