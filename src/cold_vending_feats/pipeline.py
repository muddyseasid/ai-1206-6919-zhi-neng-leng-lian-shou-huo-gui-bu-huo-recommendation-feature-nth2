"""Top-level orchestration pipeline linking all cold vending feature modules."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence
import uuid

from .cabinet_feat_vault import (
    CabinetFeatVault,
    build_bridge_policy,
    build_outage_policy,
)
from .cabinet_stream_guard import CabinetStreamGuard, GuardedTelemetryRecord
from .probe_schema_bridge import ProbeSchemaBridge
from .restock_batch_pack import CabinetShelfInput, RestockBatchPacker
from .sensor_outage_mux import SensorOutageMux
from .shelf_drift_eval import ShelfDriftEvaluator
from .shelf_welford_stat import ShelfWelfordStatService, WelfordNormConfig
from .thermal_stress_rank import (
    CabinetThermalStress,
    ThermalStressRankService,
    build_thermal_stress_config,
)
from .vending_feat_audit import AuditFrameEvent, VendingFeatAudit
from .wal_db import VendingWalDb

_TARGET_TEMPS_C = {
    "chilled_fresh_0_4c": 2.0,
    "bento_warm_chill_2_6c": 4.0,
    "dairy_cold_1_5c": 3.0,
    "frozen_dessert_minus18c": -18.0,
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_json_file(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        return dict(json.load(handle))


class ColdVendingFeaturePipeline:
    """Coordinates stream guard, schema bridge, Welford stats, outage mux, batch pack, vault, and audit."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        baselines_path: str | Path | None = None,
        audit_export_path: str | Path | None = None,
    ) -> None:
        root = _repo_root()
        self.db_path = Path(
            db_path or os.environ.get("COLD_VENDING_DB_PATH") or "/tmp/cold_vending_feats.sqlite3"
        )
        self.policy_path = Path(
            policy_path
            or os.environ.get("COLD_VENDING_POLICY_PATH")
            or (root / "configs" / "vending_feat_policy.json")
        )
        self.baselines_path = Path(
            baselines_path
            or os.environ.get("COLD_VENDING_BASELINES_PATH")
            or (root / "configs" / "cabinet_baselines.json")
        )
        self.audit_export_path = Path(
            audit_export_path
            or os.environ.get("COLD_VENDING_AUDIT_EXPORT_PATH")
            or "/tmp/cold_vending_audit_snapshot.json"
        )

        self._initial_policy = load_json_file(self.policy_path)
        self._baselines_data = load_json_file(self.baselines_path)

        self.db = VendingWalDb(self.db_path)
        self.vault = CabinetFeatVault(self.db)

        active = self.vault.get_active_policy()
        if active is None:
            active = self.vault.ensure_initialized(self._initial_policy, actor="pipeline_init")

        self.stream_guard = CabinetStreamGuard()
        self.schema_bridge = ProbeSchemaBridge(
            build_bridge_policy(active.policy_payload, active.config_hash)
        )
        self.outage_mux = SensorOutageMux.from_baseline_dict(
            build_outage_policy(active.policy_payload, active.config_hash),
            self._baselines_data,
        )
        self.audit_ledger = VendingFeatAudit(self.db, active_config_hash=active.config_hash)
        self.thermal_stress = ThermalStressRankService(
            build_thermal_stress_config(active.policy_payload, active.config_hash)
        )
        self.vault.attach_subscribers(
            bridge=self.schema_bridge,
            outage_mux=self.outage_mux,
            audit=self.audit_ledger,
            thermal_stress=self.thermal_stress,
        )

        self.welford_stat = ShelfWelfordStatService(
            WelfordNormConfig(
                eps=float(active.policy_payload.get("welford_eps", 1e-8)),
                zero_var_tol=float(active.policy_payload.get("zero_var_tol", 1e-12)),
            )
        )
        self.batch_packer = RestockBatchPacker()
        self.drift_evaluator = ShelfDriftEvaluator(
            psi_warning_threshold=float(active.policy_payload.get("psi_warning_threshold", 0.1)),
            psi_alert_threshold=float(active.policy_payload.get("psi_alert_threshold", 0.25)),
            outage_fallback_alert_rate=float(
                active.policy_payload.get("outage_fallback_alert_rate", 0.35)
            ),
        )
        self.restock_thermal_weight = float(
            active.policy_payload.get("restock_thermal_stress_weight", 0.18)
        )

    def active_policy(self) -> dict[str, Any]:
        rec = self.vault.get_active_policy()
        if rec is None:
            rec = self.vault.ensure_initialized(self._initial_policy)
        return {
            "version": rec.version,
            "schema_gen": rec.schema_gen,
            "policy_tag": rec.policy_tag,
            "config_hash": rec.config_hash,
            "dag_order": list(rec.dag_order),
            "action": rec.action,
            "actor": rec.actor,
            "created_at": rec.created_at,
        }

    def publish_policy(
        self,
        policy_payload: Mapping[str, Any],
        expected_version: int,
        actor: str = "ops_user",
    ) -> dict[str, Any]:
        report = self.vault.publish_policy(
            policy_payload=policy_payload,
            expected_version=expected_version,
            actor=actor,
        )
        self.welford_stat = ShelfWelfordStatService(
            WelfordNormConfig(
                eps=float(report.active_record.policy_payload.get("welford_eps", 1e-8)),
                zero_var_tol=float(report.active_record.policy_payload.get("zero_var_tol", 1e-12)),
            )
        )
        # 发布广播已失效旧热应力缓存，这里同步绑定新策略阈值与权重
        self.thermal_stress = ThermalStressRankService(
            build_thermal_stress_config(
                report.active_record.policy_payload, report.active_record.config_hash
            )
        )
        self.vault.attach_subscribers(thermal_stress=self.thermal_stress)
        self.restock_thermal_weight = float(
            report.active_record.policy_payload.get("restock_thermal_stress_weight", 0.18)
        )
        return {
            "version": report.active_record.version,
            "schema_gen": report.active_record.schema_gen,
            "config_hash": report.active_record.config_hash,
            "dag_order": list(report.active_record.dag_order),
            "invalidated_modules": list(report.invalidated_modules),
            "cleared_entries": {
                "probe_schema_bridge": report.bridge_cleared,
                "sensor_outage_mux": report.outage_cleared,
                "vending_feat_audit": report.audit_cleared,
                "thermal_stress_rank": report.thermal_stress_cleared,
            },
        }

    def rollback_policy(
        self,
        target_version: int,
        expected_version: int,
        actor: str = "ops_user",
    ) -> dict[str, Any]:
        report = self.vault.rollback_policy(
            target_version=target_version,
            expected_version=expected_version,
            actor=actor,
        )
        self.thermal_stress = ThermalStressRankService(
            build_thermal_stress_config(
                report.active_record.policy_payload, report.active_record.config_hash
            )
        )
        self.vault.attach_subscribers(thermal_stress=self.thermal_stress)
        self.restock_thermal_weight = float(
            report.active_record.policy_payload.get("restock_thermal_stress_weight", 0.18)
        )
        return {
            "version": report.active_record.version,
            "schema_gen": report.active_record.schema_gen,
            "config_hash": report.active_record.config_hash,
            "parent_version": report.active_record.parent_version,
            "invalidated_modules": list(report.invalidated_modules),
        }

    def _build_slot_logits(self, rec: GuardedTelemetryRecord) -> tuple[float, ...]:
        logits: list[float] = []
        for slot in rec.shelf_slots:
            scarcity = 1.0 - slot.fill_ratio
            velocity = min(slot.sales_2h / max(slot.capacity, 1.0), 2.0)
            logits.append(round(1.6 * scarcity + 0.9 * velocity + 0.3 * abs(slot.temp_delta_c), 6))
        return tuple(logits)

    def extract_restock_frames(
        self,
        events: Sequence[Mapping[str, Any]],
        cutoff_ts: Any,
        record_audit: bool = True,
    ) -> dict[str, Any]:
        """Execute full extraction pipeline across guard, bridge, outage mux, Welford, pack, and audit."""
        active = self.vault.get_active_policy()
        if active is None:
            active = self.vault.ensure_initialized(self._initial_policy)

        guard_summary = self.stream_guard.filter_stream(events, cutoff_ts)
        latest_records = guard_summary.latest_by_cabinet()

        # Count truncated events per cabinet for lineage attribution
        truncated_per_cab: dict[str, int] = {}
        for item in guard_summary.truncated_future_records:
            cid = str(item.get("cabinet_id", ""))
            truncated_per_cab[cid] = truncated_per_cab.get(cid, 0) + 1

        # 按柜归集 cutoff 前的全部历史读点，供开门后热应力时间序列积分
        history_by_cab: dict[str, list[GuardedTelemetryRecord]] = {}
        for accepted in guard_summary.accepted_records:
            history_by_cab.setdefault(accepted.cabinet_id, []).append(accepted)

        frames: list[dict[str, Any]] = []
        pack_inputs: list[CabinetShelfInput] = []
        stress_by_cab: dict[str, CabinetThermalStress] = {}

        for cid in sorted(latest_records.keys()):
            rec = latest_records[cid]
            bridged = self.schema_bridge.bridge_record(
                cabinet_id=rec.cabinet_id,
                source_schema_gen=rec.schema_gen,
                raw_temp_value=rec.raw_temp_value,
                temp_unit=rec.temp_unit,
                raw_humidity_pct=rec.raw_humidity_pct,
                raw_door_signal=rec.raw_door_signal,
                door_signal_key=rec.door_signal_key,
                shelf_slots=rec.shelf_slots,
                event_epoch_sec=rec.event_epoch_sec,
            )
            probe_res = self.outage_mux.resolve_probe(
                cabinet_id=rec.cabinet_id,
                store_id=rec.store_id,
                zone_key=rec.zone_key,
                cabinet_model=rec.cabinet_model,
                zone_type=rec.zone_type,
                primary_temp_c=bridged.zone_temp_c,
                primary_humidity_pct=bridged.zone_humidity_pct,
                event_epoch_sec=rec.event_epoch_sec,
                cutoff_epoch_sec=rec.cutoff_epoch_sec,
            )
            welford_vec = self.welford_stat.standardize_cabinet_shelves(
                cabinet_id=rec.cabinet_id,
                shelf_slots=rec.shelf_slots,
            )
            target_temp = _TARGET_TEMPS_C.get(rec.zone_type, 2.5)
            temp_dev = (
                0.0
                if probe_res.resolved_temp_c is None
                else round(probe_res.resolved_temp_c - target_temp, 6)
            )

            # 开门后热应力：逐读点走桥接+兜底仲裁解析温度，再做超温积分与质量门判断
            resolved_temps: dict[float, float | None] = {}
            sales_fingerprint_parts: list[str] = []
            for hist in history_by_cab.get(cid, ()):
                hist_bridge = self.schema_bridge.bridge_record(
                    cabinet_id=hist.cabinet_id,
                    source_schema_gen=hist.schema_gen,
                    raw_temp_value=hist.raw_temp_value,
                    temp_unit=hist.temp_unit,
                    raw_humidity_pct=hist.raw_humidity_pct,
                    raw_door_signal=hist.raw_door_signal,
                    door_signal_key=hist.door_signal_key,
                    shelf_slots=hist.shelf_slots,
                    event_epoch_sec=hist.event_epoch_sec,
                )
                hist_probe = self.outage_mux.resolve_probe(
                    cabinet_id=hist.cabinet_id,
                    store_id=hist.store_id,
                    zone_key=hist.zone_key,
                    cabinet_model=hist.cabinet_model,
                    zone_type=hist.zone_type,
                    primary_temp_c=hist_bridge.zone_temp_c,
                    primary_humidity_pct=hist_bridge.zone_humidity_pct,
                    event_epoch_sec=hist.event_epoch_sec,
                    cutoff_epoch_sec=hist.cutoff_epoch_sec,
                )
                resolved_temps[id(hist)] = hist_probe.resolved_temp_c
                # 货道销量指纹进入热应力缓存键：销量更正后旧缓存失效并重算补货分
                sales_fingerprint_parts.append(
                    "|".join(
                        f"{s.slot_id}:{s.stock_qty}:{s.capacity}:{s.sales_2h}"
                        for s in hist.shelf_slots
                    )
                )
            stress = self.thermal_stress.compute_cabinet_stress(
                cabinet_id=cid,
                records=history_by_cab.get(cid, ()),
                resolved_temps=resolved_temps,
                sales_fingerprint=";".join(sales_fingerprint_parts),
            )
            stress_by_cab[cid] = stress

            logits = self._build_slot_logits(rec)
            pack_inputs.append(
                CabinetShelfInput(
                    cabinet_id=rec.cabinet_id,
                    shelf_rows=welford_vec.standardized_matrix,
                    slot_urgency_logits=logits,
                    probe_confidence=probe_res.confidence,
                    temp_deviation_c=temp_dev,
                    thermal_stress_score=stress.thermal_stress_score,
                    thermal_stress_weight=self.restock_thermal_weight,
                )
            )
            frame_id = f"frm-{rec.cabinet_id}-{uuid.uuid4().hex[:8]}"
            trunc_count = truncated_per_cab.get(rec.cabinet_id, 0)
            fallback_reason = ",".join(probe_res.reason_codes)

            frame_dict = {
                "frame_id": frame_id,
                "cabinet_id": rec.cabinet_id,
                "store_id": rec.store_id,
                "zone_type": rec.zone_type,
                "source_schema_gen": bridged.source_schema_gen,
                "target_schema_gen": bridged.target_schema_gen,
                "config_hash": active.config_hash,
                "dag_order": list(active.dag_order),
                "resolved_temp_c": probe_res.resolved_temp_c,
                "resolved_humidity_pct": probe_res.resolved_humidity_pct,
                "door_open_freq_hr": bridged.door_open_freq_hr,
                "temp_bin_idx": bridged.temp_bin_idx,
                "door_freq_bin_idx": bridged.door_freq_bin_idx,
                "mean_fill_ratio": bridged.mean_fill_ratio,
                "total_sales_2h": bridged.total_sales_2h,
                "temp_deviation_c": temp_dev,
                "fallback_tier": probe_res.fallback_tier,
                "tier_label": probe_res.tier_label,
                "probe_confidence": probe_res.confidence,
                "ood_rejected": probe_res.ood_rejected,
                "probe_reasons": list(probe_res.reason_codes),
                "sentinel_fields": list(rec.sentinel_fields),
                "zero_variance_channels": list(welford_vec.zero_variance_channels),
                "truncated_future_events": trunc_count,
                "migration_notes": list(bridged.migration_notes),
                # 开门后热应力可核对明细：门店直接在特征帧内核对积分过程与排序资格
                "thermal_stress": {
                    "door_open_epoch_sec": stress.door_open_epoch_sec,
                    "target_temp_c": stress.target_temp_c,
                    "window_span_sec": stress.window_span_sec,
                    "valid_reading_count": stress.valid_reading_count,
                    "integrated_overtemp_c_sec": stress.integrated_overtemp_c_sec,
                    "peak_temp_c": stress.peak_temp_c,
                    "max_excess_temp_c": stress.max_excess_temp_c,
                    "door_open_freq_hr": stress.door_open_freq_hr,
                    "door_stress_component": stress.door_stress_component,
                    "overtemperature_stress_component": stress.overtemperature_stress_component,
                    "thermal_stress_score": stress.thermal_stress_score,
                    "busy_hour_window": stress.busy_hour_window,
                    "rankable": stress.rankable,
                    "cache_hit": stress.cache_hit,
                    "quality_codes": list(stress.quality_codes),
                    "overtemp_segments": [asdict(seg) for seg in stress.overtemp_segments],
                },
            }
            frames.append(frame_dict)

            if record_audit:
                self.audit_ledger.record_frame(
                    AuditFrameEvent(
                        frame_id=frame_id,
                        cabinet_id=rec.cabinet_id,
                        store_id=rec.store_id,
                        schema_gen=active.schema_gen,
                        config_hash=active.config_hash,
                        fallback_tier=probe_res.fallback_tier,
                        fallback_reason=fallback_reason,
                        truncated_future_count=trunc_count,
                        payload={
                            "source_schema_gen": bridged.source_schema_gen,
                            "resolved_temp_c": probe_res.resolved_temp_c,
                            "ood_rejected": probe_res.ood_rejected,
                            "thermal_stress_score": stress.thermal_stress_score,
                            "thermal_quality_codes": list(stress.quality_codes),
                            "thermal_rankable": stress.rankable,
                        },
                    )
                )

        packed = self.batch_packer.pack_batch(pack_inputs)
        batch_diff = self.batch_packer.max_single_vs_batch_diff(pack_inputs)
        urgency_by_cab = {
            cid: score
            for cid, score in zip(packed.cabinet_ids, packed.cabinet_urgency_scores)
        }
        for idx, frame in enumerate(frames):
            frame["restock_urgency_score"] = packed.cabinet_urgency_scores[idx]
            frame["pooled_shelf_vector"] = list(packed.pooled_cabinet_vectors[idx])
            frame["slot_attention_weights"] = list(packed.slot_attention_weights[idx])

        # 门店按开门后热应力排补货先后；质量不足的柜排末尾并保留拒排序诊断
        store_rankings: list[dict[str, Any]] = []
        stresses_by_store: dict[str, list[CabinetThermalStress]] = {}
        for cid, stress in stress_by_cab.items():
            stresses_by_store.setdefault(stress.store_id, []).append(stress)
        for store_id in sorted(stresses_by_store.keys()):
            ranking = self.thermal_stress.rank_store_restock(
                store_id=store_id,
                stresses=stresses_by_store[store_id],
                urgency_scores=urgency_by_cab,
                cutoff_epoch_sec=guard_summary.cutoff_epoch_sec,
            )
            store_rankings.append(asdict(ranking))
            rank_by_cab = {entry.cabinet_id: entry.rank for entry in ranking.ranking}
            for frame in frames:
                if frame["store_id"] == store_id:
                    frame["restock_rank"] = rank_by_cab.get(frame["cabinet_id"])

        return {
            "policy_version": active.version,
            "schema_gen": active.schema_gen,
            "config_hash": active.config_hash,
            "cutoff_epoch_sec": guard_summary.cutoff_epoch_sec,
            "accepted_event_count": len(guard_summary.accepted_records),
            "truncated_future_count": len(guard_summary.truncated_future_records),
            "rejected_malformed_count": len(guard_summary.rejected_malformed_records),
            "leading_zero_cabinet_count": guard_summary.leading_zero_cabinet_count,
            "batch_invariance_max_diff": batch_diff,
            "restock_rankings": store_rankings,
            "frames": frames,
        }

    def evaluate_drift(self, eval_payload: Mapping[str, Any]) -> dict[str, Any]:
        report = self.drift_evaluator.evaluate_slices(
            baseline_scores=eval_payload.get("baseline_scores") or [],
            current_scores=eval_payload.get("current_scores") or [],
            bin_edges=eval_payload.get("bin_edges") or [],
            cohorts=eval_payload.get("cohorts") or [],
        )
        return {
            "psi": asdict(report.psi_result),
            "overall_leak_count": report.overall_leak_count,
            "overall_fallback_rate": report.overall_fallback_rate,
            "alert_codes": list(report.alert_codes),
            "cohort_status_summary": dict(report.cohort_status_summary),
            "cohorts": [asdict(c) for c in report.cohorts],
        }

    def export_audit_snapshot(self, target_path: str | Path | None = None) -> dict[str, Any]:
        dest = Path(target_path) if target_path else self.audit_export_path
        return self.audit_ledger.export_snapshot(dest)
