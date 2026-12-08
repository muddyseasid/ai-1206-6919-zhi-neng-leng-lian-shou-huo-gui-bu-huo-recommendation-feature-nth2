"""Feature schema vault with DAG cycle detection, WAL optimistic locking, and cache invalidation."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from ..probe_schema_bridge import ProbeSchemaBridge, SchemaBridgePolicy
from ..sensor_outage_mux import OutagePolicyConfig, SensorOutageMux
from ..vending_feat_audit import VendingFeatAudit
from ..wal_db import VendingWalDb
from .contracts import (
    FeatureDagCycleError,
    PolicyBroadcastReport,
    PolicyVersionRecord,
    StalePolicyVersionError,
)

if TYPE_CHECKING:  # 避免与 thermal_stress_rank 形成运行时循环导入
    from ..thermal_stress_rank import ThermalStressRankService


def validate_derivation_dag(dag: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """Detect cycles/missing dependencies in derived feature DAG and return topological order."""
    if not isinstance(dag, Mapping) or not dag:
        raise FeatureDagCycleError("FEATURE_DAG_EMPTY: derivation_dag cannot be empty")

    for node, deps in dag.items():
        if not isinstance(node, str) or not node.strip():
            raise FeatureDagCycleError("FEATURE_DAG_INVALID_NODE: empty feature name")
        for dep in deps:
            if dep == node:
                raise FeatureDagCycleError(
                    f"FEATURE_DAG_CYCLE: self-dependency on {node}",
                    cycle_path=(node, node),
                )
            if dep not in dag:
                raise FeatureDagCycleError(
                    f"FEATURE_DAG_UNKNOWN_DEP: {node} depends on undeclared feature {dep}",
                    cycle_path=(node, dep),
                )

    state: dict[str, int] = {node: 0 for node in dag}
    stack: list[str] = []
    topo_order: list[str] = []

    def dfs(current: str) -> None:
        state[current] = 1
        stack.append(current)
        for dep in dag[current]:
            st = state[dep]
            if st == 1:
                idx = stack.index(dep)
                cycle = tuple(stack[idx:] + [dep])
                raise FeatureDagCycleError(
                    f"FEATURE_DAG_CYCLE: {' -> '.join(cycle)}",
                    cycle_path=cycle,
                )
            if st == 0:
                dfs(dep)
        stack.pop()
        state[current] = 2
        topo_order.append(current)

    for node in sorted(dag.keys()):
        if state[node] == 0:
            dfs(node)

    return tuple(topo_order)


def compute_policy_config_hash(
    policy_payload: Mapping[str, Any],
    dag_order: Sequence[str],
) -> str:
    """Compute canonical SHA-256 fingerprint over policy rules and topological feature order."""
    canonical = json.dumps(
        {"policy": policy_payload, "dag_order": list(dag_order)},
        sort_keys=True,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def build_bridge_policy(policy_payload: Mapping[str, Any], config_hash: str) -> SchemaBridgePolicy:
    return SchemaBridgePolicy(
        schema_gen=str(policy_payload.get("schema_gen", "v3")),
        config_hash=config_hash,
        temp_bin_edges_c=tuple(float(x) for x in policy_payload.get("temp_bin_edges_c", [-20, -5, 0, 4, 8, 15])),
        door_freq_bin_edges_per_hr=tuple(
            float(x) for x in policy_payload.get("door_freq_bin_edges_per_hr", [0, 2, 6, 15, 30])
        ),
    )


def build_outage_policy(policy_payload: Mapping[str, Any], config_hash: str) -> OutagePolicyConfig:
    raw_bounds = policy_payload.get("temp_ood_bounds_c") or {}
    bounds = {str(k): (float(v[0]), float(v[1])) for k, v in raw_bounds.items()}
    hum_bounds = policy_payload.get("humidity_ood_bounds_pct") or [15.0, 98.0]
    conf = policy_payload.get("fallback_confidence") or {}
    return OutagePolicyConfig(
        config_hash=config_hash,
        max_probe_staleness_sec=float(policy_payload.get("max_probe_staleness_sec", 300.0)),
        temp_ood_bounds_c=bounds,
        humidity_ood_bounds_pct=(float(hum_bounds[0]), float(hum_bounds[1])),
        probe_zscore_ood_limit=float(policy_payload.get("probe_zscore_ood_limit", 4.5)),
        tier1_confidence=float(conf.get("tier1_primary", 1.0)),
        tier2_confidence=float(conf.get("tier2_zone_peer", 0.78)),
        tier3_confidence=float(conf.get("tier3_store_baseline", 0.52)),
    )


class CabinetFeatVault:
    """Manages feature schema versions under WAL locking and broadcasts cache invalidations."""

    def __init__(
        self,
        db: VendingWalDb,
        bridge: ProbeSchemaBridge | None = None,
        outage_mux: SensorOutageMux | None = None,
        audit: VendingFeatAudit | None = None,
        thermal_stress: "ThermalStressRankService | None" = None,
    ) -> None:
        self._db = db
        self._bridge = bridge
        self._outage_mux = outage_mux
        self._audit = audit
        self._thermal_stress = thermal_stress

    def attach_subscribers(
        self,
        bridge: ProbeSchemaBridge | None = None,
        outage_mux: SensorOutageMux | None = None,
        audit: VendingFeatAudit | None = None,
        thermal_stress: "ThermalStressRankService | None" = None,
    ) -> None:
        if bridge is not None:
            self._bridge = bridge
        if outage_mux is not None:
            self._outage_mux = outage_mux
        if audit is not None:
            self._audit = audit
        if thermal_stress is not None:
            self._thermal_stress = thermal_stress

    def _row_to_record(self, row: Any) -> PolicyVersionRecord:
        return PolicyVersionRecord(
            version=int(row["version"]),
            schema_gen=str(row["schema_gen"]),
            policy_tag=str(row["policy_tag"]),
            config_hash=str(row["config_hash"]),
            policy_payload=json.loads(str(row["policy_json"])),
            dag_order=tuple(json.loads(str(row["dag_order_json"]))),
            is_active=bool(int(row["is_active"])),
            parent_version=None if row["parent_version"] is None else int(row["parent_version"]),
            action=str(row["action"]),
            actor=str(row["actor"]),
            created_at=str(row["created_at"]),
        )

    def get_active_policy(self) -> PolicyVersionRecord | None:
        with self._db.read_session() as conn:
            row = conn.execute(
                "SELECT * FROM feature_schema_versions WHERE is_active = 1 ORDER BY version DESC LIMIT 1"
            ).fetchone()
        return None if row is None else self._row_to_record(row)

    def list_versions(self) -> list[PolicyVersionRecord]:
        with self._db.read_session() as conn:
            rows = conn.execute("SELECT * FROM feature_schema_versions ORDER BY version ASC").fetchall()
        return [self._row_to_record(r) for r in rows]

    def _broadcast_invalidation(self, record: PolicyVersionRecord) -> PolicyBroadcastReport:
        from ..thermal_stress_rank import build_thermal_stress_config

        invalidated: list[str] = []
        bridge_cleared = 0
        outage_cleared = 0
        audit_cleared = 0
        thermal_cleared = 0

        if self._bridge is not None:
            bridge_cleared = self._bridge.invalidate_for_policy(
                build_bridge_policy(record.policy_payload, record.config_hash)
            )
            invalidated.append("probe_schema_bridge")
        if self._outage_mux is not None:
            outage_cleared = self._outage_mux.invalidate_for_policy(
                build_outage_policy(record.policy_payload, record.config_hash)
            )
            invalidated.append("sensor_outage_mux")
        if self._audit is not None:
            audit_cleared = self._audit.invalidate_for_policy(record.config_hash)
            invalidated.append("vending_feat_audit")
        if self._thermal_stress is not None:
            thermal_cleared = self._thermal_stress.invalidate_for_policy(
                build_thermal_stress_config(record.policy_payload, record.config_hash)
            )
            invalidated.append("thermal_stress_rank")

        return PolicyBroadcastReport(
            active_record=record,
            bridge_cleared=bridge_cleared,
            outage_cleared=outage_cleared,
            audit_cleared=audit_cleared,
            invalidated_modules=tuple(invalidated),
            thermal_stress_cleared=thermal_cleared,
        )

    def ensure_initialized(
        self,
        initial_policy: Mapping[str, Any],
        actor: str = "system_bootstrap",
    ) -> PolicyVersionRecord:
        existing = self.get_active_policy()
        if existing is not None:
            self._broadcast_invalidation(existing)
            return existing
        report = self.publish_policy(initial_policy, expected_version=0, actor=actor, action="BOOTSTRAP")
        return report.active_record

    def publish_policy(
        self,
        policy_payload: Mapping[str, Any],
        expected_version: int,
        actor: str = "feature_ops",
        action: str = "UPGRADE",
    ) -> PolicyBroadcastReport:
        """Validate DAG, enforce WAL optimistic lock, persist version, and broadcast invalidation."""
        dag_order = validate_derivation_dag(policy_payload.get("derivation_dag") or {})
        schema_gen = str(policy_payload.get("schema_gen") or "v3").strip().lower()
        policy_tag = str(policy_payload.get("policy_tag") or f"policy-{schema_gen}").strip()
        config_hash = compute_policy_config_hash(policy_payload, dag_order)
        now_iso = datetime.now(timezone.utc).isoformat()
        policy_json = json.dumps(policy_payload, sort_keys=True, ensure_ascii=False)
        dag_json = json.dumps(list(dag_order), ensure_ascii=False)

        with self._db.immediate_tx() as conn:
            meta = conn.execute(
                "SELECT active_version FROM policy_state_meta WHERE singleton_id = 1"
            ).fetchone()
            current_active = int(meta["active_version"]) if meta is not None else 0
            if int(expected_version) != current_active:
                raise StalePolicyVersionError(int(expected_version), current_active)

            max_row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS max_ver FROM feature_schema_versions"
            ).fetchone()
            next_version = int(max_row["max_ver"]) + 1

            conn.execute("UPDATE feature_schema_versions SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                """
                INSERT INTO feature_schema_versions (
                    version, schema_gen, policy_tag, config_hash, policy_json, dag_order_json,
                    is_active, parent_version, action, actor, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    next_version,
                    schema_gen,
                    policy_tag,
                    config_hash,
                    policy_json,
                    dag_json,
                    current_active if current_active > 0 else None,
                    action,
                    actor,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO policy_state_meta (singleton_id, active_version, active_config_hash, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    active_version = excluded.active_version,
                    active_config_hash = excluded.active_config_hash,
                    updated_at = excluded.updated_at
                """,
                (next_version, config_hash, now_iso),
            )
            saved_row = conn.execute(
                "SELECT * FROM feature_schema_versions WHERE version = ?",
                (next_version,),
            ).fetchone()

        record = self._row_to_record(saved_row)
        return self._broadcast_invalidation(record)

    def rollback_policy(
        self,
        target_version: int,
        expected_version: int,
        actor: str = "feature_ops",
    ) -> PolicyBroadcastReport:
        """Roll back to an earlier schema version by issuing a new monotonic active version."""
        with self._db.immediate_tx() as conn:
            meta = conn.execute(
                "SELECT active_version FROM policy_state_meta WHERE singleton_id = 1"
            ).fetchone()
            current_active = int(meta["active_version"]) if meta is not None else 0
            if int(expected_version) != current_active:
                raise StalePolicyVersionError(int(expected_version), current_active)

            target_row = conn.execute(
                "SELECT * FROM feature_schema_versions WHERE version = ?",
                (int(target_version),),
            ).fetchone()
            if target_row is None:
                raise ValueError(f"UNKNOWN_TARGET_VERSION:{target_version}")
            target_payload = json.loads(str(target_row["policy_json"]))
            dag_order = validate_derivation_dag(target_payload.get("derivation_dag") or {})
            config_hash = compute_policy_config_hash(target_payload, dag_order)
            now_iso = datetime.now(timezone.utc).isoformat()

            max_row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS max_ver FROM feature_schema_versions"
            ).fetchone()
            next_version = int(max_row["max_ver"]) + 1

            conn.execute("UPDATE feature_schema_versions SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                """
                INSERT INTO feature_schema_versions (
                    version, schema_gen, policy_tag, config_hash, policy_json, dag_order_json,
                    is_active, parent_version, action, actor, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'ROLLBACK', ?, ?)
                """,
                (
                    next_version,
                    str(target_row["schema_gen"]),
                    str(target_row["policy_tag"]),
                    config_hash,
                    str(target_row["policy_json"]),
                    str(target_row["dag_order_json"]),
                    int(target_version),
                    actor,
                    now_iso,
                ),
            )
            conn.execute(
                """
                UPDATE policy_state_meta
                SET active_version = ?, active_config_hash = ?, updated_at = ?
                WHERE singleton_id = 1
                """,
                (next_version, config_hash, now_iso),
            )
            saved_row = conn.execute(
                "SELECT * FROM feature_schema_versions WHERE version = ?",
                (next_version,),
            ).fetchone()

        record = self._row_to_record(saved_row)
        return self._broadcast_invalidation(record)
