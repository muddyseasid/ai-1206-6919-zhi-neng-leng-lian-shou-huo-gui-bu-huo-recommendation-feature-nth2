import unittest

from cold_vending_feats.probe_schema_bridge import (
    ProbeSchemaBridge,
    SchemaBridgePolicy,
    assign_half_open_bin,
    convert_door_signal_per_hr,
    convert_temp_to_celsius,
)


class TestProbeSchemaBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = SchemaBridgePolicy(
            schema_gen="v3",
            config_hash="hash-v3-initial",
            temp_bin_edges_c=(-20.0, -5.0, 0.0, 4.0, 8.0, 15.0),
            door_freq_bin_edges_per_hr=(0.0, 2.0, 6.0, 15.0, 30.0),
        )
        self.bridge = ProbeSchemaBridge(self.policy)

    def test_v1_fahrenheit_and_15m_door_scaled_to_v3(self) -> None:
        out = self.bridge.bridge_record(
            cabinet_id="00419",
            source_schema_gen="v1",
            raw_temp_value=36.5,
            temp_unit="F",
            raw_humidity_pct=None,
            raw_door_signal=3.0,
            door_signal_key="door_events_15m",
            shelf_slots=[{"stock_qty": 4, "capacity": 12, "sales_2h": 7}],
        )
        self.assertAlmostEqual(out.zone_temp_c, 2.5, places=5)
        self.assertEqual(out.door_open_freq_hr, 12.0)
        self.assertIn("TEMP_F_TO_C", out.migration_notes)
        self.assertIn("DOOR_15M_SCALED_4X", out.migration_notes)
        self.assertIn("V1_HUMIDITY_ABSENT_DEFERRED", out.migration_notes)

    def test_v2_kelvin_and_1h_alias_conversion(self) -> None:
        temp_c, note_t = convert_temp_to_celsius(276.15, "K")
        door_hr, note_d = convert_door_signal_per_hr(14.0, "door_open_count_1h")
        self.assertAlmostEqual(temp_c, 3.0, places=5)
        self.assertEqual(note_t, "TEMP_K_TO_C")
        self.assertEqual(door_hr, 14.0)
        self.assertEqual(note_d, "DOOR_1H_ALIAS_MAPPED")

    def test_half_open_bin_boundaries(self) -> None:
        edges = (-20.0, -5.0, 0.0, 4.0, 8.0, 15.0)
        self.assertEqual(assign_half_open_bin(None, edges), -1)
        self.assertEqual(assign_half_open_bin(0.0, edges), 2)
        self.assertEqual(assign_half_open_bin(3.99, edges), 2)
        self.assertEqual(assign_half_open_bin(4.0, edges), 3)
        self.assertEqual(assign_half_open_bin(25.0, edges), 4)

    def test_memo_cache_hit_and_invalidation_on_policy_change(self) -> None:
        first = self.bridge.bridge_record(
            cabinet_id="00419",
            source_schema_gen="v3",
            raw_temp_value=2.5,
            temp_unit="C",
            raw_humidity_pct=65.0,
            raw_door_signal=8.0,
            door_signal_key="door_open_freq_hr",
            event_epoch_sec=100.0,
        )
        second = self.bridge.bridge_record(
            cabinet_id="00419",
            source_schema_gen="v3",
            raw_temp_value=2.5,
            temp_unit="C",
            raw_humidity_pct=65.0,
            raw_door_signal=8.0,
            door_signal_key="door_open_freq_hr",
            event_epoch_sec=100.0,
        )
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.temp_bin_idx, 2)

        updated = SchemaBridgePolicy(
            schema_gen="v3",
            config_hash="hash-v3-rebinned",
            temp_bin_edges_c=(-20.0, 0.0, 2.0, 6.0, 15.0),
            door_freq_bin_edges_per_hr=(0.0, 5.0, 15.0, 30.0),
        )
        cleared = self.bridge.invalidate_for_policy(updated)
        self.assertEqual(cleared, 1)
        third = self.bridge.bridge_record(
            cabinet_id="00419",
            source_schema_gen="v3",
            raw_temp_value=2.5,
            temp_unit="C",
            raw_humidity_pct=65.0,
            raw_door_signal=8.0,
            door_signal_key="door_open_freq_hr",
            event_epoch_sec=100.0,
        )
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-v3-rebinned")

    def test_sales_correction_same_timestamp_invalidates_cached_features(self) -> None:
        slots_v1 = [
            {"slot_id": "S01", "stock_qty": 8, "capacity": 10, "sales_2h": 3},
        ]
        first = self.bridge.bridge_record(
            cabinet_id="00419",
            source_schema_gen="v3",
            raw_temp_value=2.5,
            temp_unit="C",
            raw_humidity_pct=65.0,
            raw_door_signal=8.0,
            door_signal_key="door_open_freq_hr",
            shelf_slots=slots_v1,
            event_epoch_sec=100.0,
        )
        self.assertFalse(first.cache_hit)
        self.assertEqual(first.total_sales_2h, 3.0)

        # 同一 event_ts 的货道销量更正：旧缓存必须失效并重算销量特征
        slots_corrected = [
            {"slot_id": "S01", "stock_qty": 2, "capacity": 10, "sales_2h": 12},
        ]
        second = self.bridge.bridge_record(
            cabinet_id="00419",
            source_schema_gen="v3",
            raw_temp_value=2.5,
            temp_unit="C",
            raw_humidity_pct=65.0,
            raw_door_signal=8.0,
            door_signal_key="door_open_freq_hr",
            shelf_slots=slots_corrected,
            event_epoch_sec=100.0,
        )
        self.assertFalse(second.cache_hit)
        self.assertEqual(second.total_sales_2h, 12.0)
        self.assertNotEqual(first.mean_fill_ratio, second.mean_fill_ratio)

        # 未更正的重复请求仍命中缓存
        third = self.bridge.bridge_record(
            cabinet_id="00419",
            source_schema_gen="v3",
            raw_temp_value=2.5,
            temp_unit="C",
            raw_humidity_pct=65.0,
            raw_door_signal=8.0,
            door_signal_key="door_open_freq_hr",
            shelf_slots=slots_corrected,
            event_epoch_sec=100.0,
        )
        self.assertTrue(third.cache_hit)

    def test_stale_expected_config_hash_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.bridge.bridge_record(
                cabinet_id="00419",
                source_schema_gen="v3",
                raw_temp_value=2.5,
                temp_unit="C",
                raw_humidity_pct=65.0,
                raw_door_signal=8.0,
                door_signal_key="door_open_freq_hr",
                expected_config_hash="old-stale-hash",
            )

    def test_unsupported_schema_or_unit_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.bridge.bridge_record(
                cabinet_id="00419",
                source_schema_gen="v99",
                raw_temp_value=2.5,
                temp_unit="C",
                raw_humidity_pct=65.0,
                raw_door_signal=8.0,
                door_signal_key="door_open_freq_hr",
            )
        with self.assertRaises(ValueError):
            convert_temp_to_celsius(10.0, "Rankine")
