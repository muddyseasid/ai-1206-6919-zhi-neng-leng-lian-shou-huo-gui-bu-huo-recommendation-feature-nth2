import tempfile
from pathlib import Path
import unittest

from cold_vending_feats.cabinet_feat_vault import (
    CabinetFeatVault,
    FeatureDagCycleError,
    StalePolicyVersionError,
    validate_derivation_dag,
)
from cold_vending_feats.probe_schema_bridge import ProbeSchemaBridge, SchemaBridgePolicy
from cold_vending_feats.sensor_outage_mux import OutagePolicyConfig, SensorOutageMux
from cold_vending_feats.vending_feat_audit import VendingFeatAudit
from cold_vending_feats.wal_db import VendingWalDb


def _base_policy(schema_gen: str = "v3", tag: str = "p1") -> dict:
    return {
        "schema_gen": schema_gen,
        "policy_tag": tag,
        "max_probe_staleness_sec": 300,
        "temp_ood_bounds_c": {"chilled_fresh_0_4c": [-5.0, 14.0]},
        "humidity_ood_bounds_pct": [15.0, 98.0],
        "probe_zscore_ood_limit": 4.5,
        "temp_bin_edges_c": [-20.0, -5.0, 0.0, 4.0, 8.0, 15.0],
        "door_freq_bin_edges_per_hr": [0.0, 2.0, 6.0, 15.0, 30.0],
        "derivation_dag": {
            "zone_temp_c": [],
            "door_open_freq_hr": [],
            "temp_deviation_c": ["zone_temp_c"],
            "thermal_door_stress": ["temp_deviation_c", "door_open_freq_hr"],
        },
    }


class TestCabinetFeatVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = VendingWalDb(Path(self._tmp.name) / "vault.sqlite3")
        self.bridge = ProbeSchemaBridge(
            SchemaBridgePolicy("v3", "init", (-20.0, 0.0, 15.0), (0.0, 10.0, 30.0))
        )
        self.outage = SensorOutageMux(
            OutagePolicyConfig("init", 300.0, {"chilled_fresh_0_4c": (-5.0, 14.0)}, (15.0, 98.0))
        )
        self.audit = VendingFeatAudit(self.db, "init")
        self.vault = CabinetFeatVault(self.db, self.bridge, self.outage, self.audit)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cycle_detection_and_wal_optimistic_lock(self) -> None:
        with self.assertRaises(FeatureDagCycleError) as ctx:
            validate_derivation_dag(
                {
                    "feat_a": ["feat_b"],
                    "feat_b": ["feat_c"],
                    "feat_c": ["feat_a"],
                }
            )
        self.assertEqual(ctx.exception.code, "FEATURE_DAG_CYCLE")
        self.assertGreaterEqual(len(ctx.exception.cycle_path), 3)

        self.vault.ensure_initialized(_base_policy())
        with self.assertRaises(StalePolicyVersionError) as lock_ctx:
            self.vault.publish_policy(_base_policy(tag="stale-try"), expected_version=0)
        self.assertEqual(lock_ctx.exception.code, "STALE_VERSION_CONFLICT")
        self.assertEqual(lock_ctx.exception.actual_version, 1)

    def test_self_dependency_and_unknown_dep_rejected(self) -> None:
        with self.assertRaises(FeatureDagCycleError):
            validate_derivation_dag({"zone_temp_c": ["zone_temp_c"]})
        with self.assertRaises(FeatureDagCycleError):
            validate_derivation_dag({"thermal_stress": ["missing_parent"]})

    def test_topological_order_places_roots_before_derived(self) -> None:
        order = validate_derivation_dag(_base_policy()["derivation_dag"])
        self.assertLess(order.index("zone_temp_c"), order.index("temp_deviation_c"))
        self.assertLess(order.index("temp_deviation_c"), order.index("thermal_door_stress"))
        self.assertLess(order.index("door_open_freq_hr"), order.index("thermal_door_stress"))

    def test_publish_and_rollback_keep_monotonic_versions(self) -> None:
        v1 = self.vault.ensure_initialized(_base_policy(tag="v1-init"))
        self.assertEqual(v1.version, 1)

        p2 = _base_policy(tag="v2-tight")
        p2["max_probe_staleness_sec"] = 180
        rep2 = self.vault.publish_policy(p2, expected_version=1)
        self.assertEqual(rep2.active_record.version, 2)
        self.assertNotEqual(rep2.active_record.config_hash, v1.config_hash)

        rep3 = self.vault.rollback_policy(target_version=1, expected_version=2)
        self.assertEqual(rep3.active_record.version, 3)
        self.assertEqual(rep3.active_record.config_hash, v1.config_hash)
        self.assertEqual(rep3.active_record.action, "ROLLBACK")
        self.assertEqual(len(self.vault.list_versions()), 3)

    def test_broadcast_invalidation_updates_all_three_subscribers(self) -> None:
        self.vault.ensure_initialized(_base_policy())
        self.bridge.bridge_record("00419", "v3", 2.5, "C", 64.0, 8.0, "door_open_freq_hr")
        self.outage.resolve_probe("00419", "ST-0012", "east", "CV", "chilled_fresh_0_4c", None, None, 100, 110)
        self.audit.summarize()

        p2 = _base_policy(tag="v2-broadcast")
        p2["temp_bin_edges_c"] = [-20.0, 0.0, 3.0, 15.0]
        rep = self.vault.publish_policy(p2, expected_version=1)
        self.assertEqual(
            set(rep.invalidated_modules),
            {"probe_schema_bridge", "sensor_outage_mux", "vending_feat_audit"},
        )
        self.assertEqual(rep.bridge_cleared, 1)
        self.assertEqual(self.bridge.active_config_hash, rep.active_record.config_hash)
        self.assertEqual(self.outage.active_config_hash, rep.active_record.config_hash)
        self.assertEqual(self.audit.active_config_hash, rep.active_record.config_hash)

    def test_empty_dag_rejected(self) -> None:
        with self.assertRaises(FeatureDagCycleError):
            validate_derivation_dag({})
