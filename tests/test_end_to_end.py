import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from cold_vending_feats.cli import main as cli_main
from cold_vending_feats.http_service import run_http_server
from cold_vending_feats.pipeline import ColdVendingFeaturePipeline, load_json_file


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


class TestColdVendingEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e.sqlite3"
        self.export_path = self.tmp_dir / "audit_export.json"
        self.pipeline = ColdVendingFeaturePipeline(
            db_path=self.db_path,
            policy_path=_repo_root() / "configs" / "vending_feat_policy.json",
            baselines_path=_repo_root() / "configs" / "cabinet_baselines.json",
            audit_export_path=self.export_path,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sample_stream_truncation_conversion_and_batch_invariance(self) -> None:
        sample = load_json_file(_repo_root() / "sample_data" / "cabinet_telemetry_stream.json")
        res = self.pipeline.extract_restock_frames(
            events=sample["telemetry_events"],
            cutoff_ts=sample["cutoff_ts"],
            record_audit=True,
        )
        self.assertEqual(res["truncated_future_count"], 1)
        self.assertEqual(res["leading_zero_cabinet_count"], 3)
        self.assertLess(res["batch_invariance_max_diff"], 1e-6)

        by_id = {f["cabinet_id"]: f for f in res["frames"]}
        self.assertIn("00419", by_id)
        self.assertIn("00082", by_id)
        self.assertAlmostEqual(by_id["00419"]["resolved_temp_c"], 2.5, places=4)
        self.assertEqual(by_id["00419"]["door_open_freq_hr"], 12.0)
        self.assertEqual(by_id["00082"]["fallback_tier"], 2)
        self.assertIn("temp_delta_c", by_id["00082"]["zero_variance_channels"])

    def test_degraded_outage_sample_and_atomic_audit_export(self) -> None:
        outage = load_json_file(_repo_root() / "sample_data" / "probe_outage_scenarios.json")
        res = self.pipeline.extract_restock_frames(
            events=outage["outage_cases"],
            cutoff_ts=outage["cutoff_ts"],
            record_audit=True,
        )
        by_id = {f["cabinet_id"]: f for f in res["frames"]}
        self.assertEqual(by_id["00419"]["fallback_tier"], 2)
        self.assertTrue(by_id["00419"]["ood_rejected"])
        self.assertEqual(by_id["00905"]["fallback_tier"], 3)
        self.assertEqual(by_id["00999"]["fallback_tier"], 0)
        self.assertTrue(by_id["00999"]["ood_rejected"])

        export_res = self.pipeline.export_audit_snapshot()
        self.assertTrue(export_res["chain_valid"])
        self.assertTrue(self.export_path.is_file())

    def test_policy_upgrade_invalidates_downstream_caches(self) -> None:
        sample = load_json_file(_repo_root() / "sample_data" / "cabinet_telemetry_stream.json")
        first = self.pipeline.extract_restock_frames(sample["telemetry_events"], sample["cutoff_ts"])
        old_hash = first["config_hash"]
        self.assertGreater(self.pipeline.schema_bridge.cache_size, 0)
        self.pipeline.audit_ledger.summarize()
        self.assertGreater(self.pipeline.audit_ledger.summary_cache_size, 0)

        new_policy = load_json_file(_repo_root() / "configs" / "vending_feat_policy.json")
        new_policy["policy_tag"] = "fresh-vending-v4-rebin"
        new_policy["temp_bin_edges_c"] = [-20.0, 0.0, 2.0, 5.0, 15.0]
        pub = self.pipeline.publish_policy(new_policy, expected_version=1, actor="e2e_test")
        self.assertEqual(pub["version"], 2)
        self.assertNotEqual(pub["config_hash"], old_hash)
        self.assertEqual(self.pipeline.schema_bridge.cache_size, 0)
        self.assertEqual(self.pipeline.outage_mux.peer_cache_size, 0)
        self.assertEqual(self.pipeline.audit_ledger.summary_cache_size, 0)
        self.assertEqual(self.pipeline.thermal_stress.stress_cache_size, 0)
        self.assertEqual(
            set(pub["invalidated_modules"]),
            {
                "probe_schema_bridge",
                "sensor_outage_mux",
                "vending_feat_audit",
                "thermal_stress_rank",
            },
        )

    def test_thermal_stress_ranking_and_quality_gate_in_frames(self) -> None:
        common = {
            "store_id": "ST-777",
            "zone_key": "east-cbd",
            "cabinet_model": "CV-400Pro",
            "zone_type": "chilled_fresh_0_4c",
            "schema_gen": "v3",
            "temp_unit": "C",
            "humidity_value": 60.0,
        }
        slots = [{"slot_id": "S1", "stock_qty": 6, "capacity": 10, "sales_2h": 3}]
        events = [
            {**common, "cabinet_id": "01001", "event_ts": 1000, "temp_value": 3.0,
             "door_open_freq_hr": 10.0, "shelf_slots": slots},
            {**common, "cabinet_id": "01001", "event_ts": 1120, "temp_value": 7.0,
             "door_open_freq_hr": 10.0, "shelf_slots": slots},
            {**common, "cabinet_id": "01001", "event_ts": 1240, "temp_value": 8.0,
             "door_open_freq_hr": 10.0, "shelf_slots": slots},
            {**common, "cabinet_id": "01002", "event_ts": 1000, "temp_value": 2.5,
             "door_open_freq_hr": 2.0, "shelf_slots": slots},
            {**common, "cabinet_id": "01002", "event_ts": 1120, "temp_value": 2.8,
             "door_open_freq_hr": 2.0, "shelf_slots": slots},
            {**common, "cabinet_id": "01002", "event_ts": 1240, "temp_value": 2.6,
             "door_open_freq_hr": 2.0, "shelf_slots": slots},
        ]
        res = self.pipeline.extract_restock_frames(events, cutoff_ts=2000, record_audit=False)
        ranking = res["restock_rankings"][0]
        self.assertEqual(
            [e["cabinet_id"] for e in ranking["ranking"]], ["01001", "01002"]
        )
        self.assertTrue(ranking["quality_gate_passed"])
        hot = next(f for f in res["frames"] if f["cabinet_id"] == "01001")
        self.assertEqual(hot["restock_rank"], 1)
        self.assertGreater(hot["thermal_stress"]["integrated_overtemp_c_sec"], 0.0)
        self.assertTrue(hot["thermal_stress"]["rankable"])
        self.assertIn("overtemp_segments", hot["thermal_stress"])

        # 门磁频次只改门磁项：热应力与补货分必须联动
        events_high = [dict(e, door_open_freq_hr=e["door_open_freq_hr"] + 10.0) for e in events]
        res_high = self.pipeline.extract_restock_frames(
            events_high, cutoff_ts=2000, record_audit=False
        )
        hot_high = next(f for f in res_high["frames"] if f["cabinet_id"] == "01001")
        self.assertGreater(
            hot_high["thermal_stress"]["door_stress_component"],
            hot["thermal_stress"]["door_stress_component"],
        )
        self.assertNotEqual(
            hot_high["restock_urgency_score"], hot["restock_urgency_score"]
        )

    def test_sales_correction_recomputes_frame_features(self) -> None:
        events = [
            {
                "cabinet_id": "01001",
                "store_id": "ST-777",
                "zone_type": "chilled_fresh_0_4c",
                "event_ts": 1000,
                "temp_value": 3.0,
                "temp_unit": "C",
                "humidity_value": 60.0,
                "door_open_freq_hr": 6.0,
                "shelf_slots": [
                    {"slot_id": "S1", "stock_qty": 8, "capacity": 10, "sales_2h": 3}
                ],
            }
        ]
        first = self.pipeline.extract_restock_frames(events, cutoff_ts=2000, record_audit=False)
        corrected = [
            dict(events[0], shelf_slots=[
                {"slot_id": "S1", "stock_qty": 2, "capacity": 10, "sales_2h": 15}
            ])
        ]
        second = self.pipeline.extract_restock_frames(
            corrected, cutoff_ts=2000, record_audit=False
        )
        f1 = first["frames"][0]
        f2 = second["frames"][0]
        self.assertNotEqual(f1["total_sales_2h"], f2["total_sales_2h"])
        self.assertEqual(f2["total_sales_2h"], 15.0)
        self.assertNotEqual(f1["restock_urgency_score"], f2["restock_urgency_score"])
        self.assertFalse(f2["thermal_stress"]["cache_hit"])

    def test_http_restock_rank_endpoint(self) -> None:
        server = run_http_server(self.pipeline, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = {
                "cutoff_ts": 2000,
                "telemetry_events": [
                    {
                        "cabinet_id": "01001",
                        "store_id": "ST-777",
                        "zone_type": "chilled_fresh_0_4c",
                        "event_ts": 1000,
                        "temp_value": 7.0,
                        "temp_unit": "C",
                        "humidity_value": 60.0,
                        "door_open_freq_hr": 20.0,
                        "shelf_slots": [
                            {"slot_id": "S1", "stock_qty": 6, "capacity": 10, "sales_2h": 3}
                        ],
                    }
                ],
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/restock/rank",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(len(out["restock_rankings"]), 1)
            self.assertEqual(out["frames"][0]["cabinet_id"], "01001")
            self.assertTrue(out["frames"][0]["thermal_stress"]["busy_hour_window"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_drift_eval_on_sample_slices(self) -> None:
        slices = load_json_file(_repo_root() / "sample_data" / "drift_eval_slices.json")
        report = self.pipeline.evaluate_drift(slices)
        self.assertEqual(report["psi"]["status_code"], "OK")
        self.assertEqual(report["overall_leak_count"], 1)
        self.assertEqual(report["cohort_status_summary"]["empty-maintenance-cohort"], "EMPTY_COHORT")
        self.assertEqual(report["cohort_status_summary"]["quiet-night-zero-pos"], "NO_POSITIVE_SAMPLES")
        self.assertIn("LEAKAGE_DETECTED", report["alert_codes"])

    def test_cli_demo_and_degraded_commands_succeed(self) -> None:
        rc_demo = cli_main(["--db-path", str(self.db_path), "demo"])
        rc_deg = cli_main(["--db-path", str(self.db_path), "degraded"])
        self.assertEqual(rc_demo, 0)
        self.assertEqual(rc_deg, 0)

    def test_http_api_roundtrip_and_conflict_status(self) -> None:
        server = run_http_server(self.pipeline, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))["routes"]
                self.assertGreaterEqual(len(routes), 12)

            new_policy = load_json_file(_repo_root() / "configs" / "vending_feat_policy.json")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/policy/publish",
                data=json.dumps({"expected_version": 99, "policy": new_policy}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(http_err.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
