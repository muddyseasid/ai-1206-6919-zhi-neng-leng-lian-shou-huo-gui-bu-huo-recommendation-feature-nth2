import unittest

from cold_vending_feats.sensor_outage_mux import (
    OutagePolicyConfig,
    PeerProbeSample,
    SensorOutageMux,
    StoreBaselineRecord,
)


class TestSensorOutageMux(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = OutagePolicyConfig(
            config_hash="hash-outage-v1",
            max_probe_staleness_sec=300.0,
            temp_ood_bounds_c={
                "chilled_fresh_0_4c": (-5.0, 14.0),
                "frozen_dessert_minus18c": (-32.0, -4.0),
            },
            humidity_ood_bounds_pct=(15.0, 98.0),
            probe_zscore_ood_limit=4.5,
        )
        self.baselines = {
            "ST-0012": StoreBaselineRecord("ST-0012", "chilled_fresh_0_4c", 2.4, 0.65, 64.0, 8.5, 0.62),
            "ST-0103": StoreBaselineRecord("ST-0103", "chilled_fresh_0_4c", 2.9, 0.55, 68.0, 6.4, 0.66),
        }
        self.peers = {
            "east-cbd::CV-400Pro": [
                PeerProbeSample("00418", 2.2, 63.0, fresh=True),
                PeerProbeSample("00420", 2.6, 65.0, fresh=True),
                PeerProbeSample("00422", -99.9, 145.0, fresh=True),
            ]
        }
        self.mux = SensorOutageMux(self.policy, self.baselines, self.peers)

    def test_tier1_healthy_primary_probe(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00419",
            store_id="ST-0012",
            zone_key="east-cbd",
            cabinet_model="CV-400Pro",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=2.5,
            primary_humidity_pct=64.5,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=1120.0,
        )
        self.assertEqual(res.fallback_tier, 1)
        self.assertEqual(res.confidence, 1.0)
        self.assertFalse(res.ood_rejected)
        self.assertEqual(res.resolved_temp_c, 2.5)

    def test_ood_spike_rejected_and_tiered_fallback(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00419",
            store_id="ST-0012",
            zone_key="east-cbd",
            cabinet_model="CV-400Pro",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=-99.9,
            primary_humidity_pct=142.0,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=1050.0,
        )
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.fallback_tier, 2)
        self.assertAlmostEqual(res.resolved_temp_c, 2.4, places=5)
        self.assertEqual(res.peer_sample_count, 2)
        self.assertIn("OOD_PROBE_SPIKE", res.reason_codes)
        self.assertIn("TIER2_PEER_FALLBACK", res.reason_codes)

    def test_stale_probe_without_peers_falls_to_tier3_store_baseline(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00905",
            store_id="ST-0103",
            zone_key="west-office",
            cabinet_model="CV-310Lite",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=3.0,
            primary_humidity_pct=66.0,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=2000.0,
        )
        self.assertEqual(res.fallback_tier, 3)
        self.assertEqual(res.resolved_temp_c, 2.9)
        self.assertEqual(res.resolved_humidity_pct, 68.0)
        self.assertIn("STALE_PROBE_READING", res.reason_codes)
        self.assertIn("TIER3_STORE_BASELINE", res.reason_codes)

    def test_unknown_store_and_ood_returns_unavailable_reject(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00999",
            store_id="ST-9999",
            zone_key="unknown",
            cabinet_model="CV-Unknown",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=185.0,
            primary_humidity_pct=-12.0,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=1020.0,
        )
        self.assertEqual(res.fallback_tier, 0)
        self.assertEqual(res.tier_label, "unavailable")
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.confidence, 0.0)
        self.assertIn("UNAVAILABLE_OOD_REJECT", res.reason_codes)

    def test_zscore_ood_gate_catches_in_bounds_anomaly(self) -> None:
        res = self.mux.resolve_probe(
            cabinet_id="00419",
            store_id="ST-0012",
            zone_key="east-cbd",
            cabinet_model="CV-400Pro",
            zone_type="chilled_fresh_0_4c",
            primary_temp_c=9.8,
            primary_humidity_pct=64.0,
            event_epoch_sec=1000.0,
            cutoff_epoch_sec=1020.0,
        )
        self.assertTrue(res.ood_rejected)
        self.assertIn("OOD_ZSCORE_EXCEEDED", res.reason_codes)
        self.assertEqual(res.fallback_tier, 2)

    def test_peer_cache_hit_and_policy_invalidation(self) -> None:
        first = self.mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1020.0,
        )
        second = self.mux.resolve_probe(
            "00419", "ST-0012", "east-cbd", "CV-400Pro", "chilled_fresh_0_4c",
            None, None, 1000.0, 1020.0,
        )
        self.assertFalse(first.peer_cache_hit)
        self.assertTrue(second.peer_cache_hit)
        cleared = self.mux.invalidate_for_policy(
            OutagePolicyConfig(
                config_hash="hash-outage-v2",
                max_probe_staleness_sec=180.0,
                temp_ood_bounds_c=self.policy.temp_ood_bounds_c,
                humidity_ood_bounds_pct=self.policy.humidity_ood_bounds_pct,
            )
        )
        self.assertEqual(cleared, 1)
        self.assertEqual(self.mux.peer_cache_size, 0)
