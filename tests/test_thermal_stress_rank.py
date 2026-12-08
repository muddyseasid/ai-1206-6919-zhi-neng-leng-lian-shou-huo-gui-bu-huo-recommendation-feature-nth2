import unittest

from cold_vending_feats.cabinet_stream_guard import CabinetStreamGuard
from cold_vending_feats.thermal_stress_rank import (
    QUALITY_INSUFFICIENT,
    QUALITY_OK,
    QUALITY_OUT_OF_ORDER,
    QUALITY_READING_GAP,
    QUALITY_SPARSE_WINDOW,
    ThermalStressConfig,
    ThermalStressRankService,
    build_thermal_stress_config,
)


def _config(**overrides) -> ThermalStressConfig:
    base = dict(
        config_hash="hash-test",
        zone_target_temp_c={"chilled_fresh_0_4c": 4.0},
        default_target_temp_c=2.5,
        max_reading_gap_sec=300.0,
        min_window_coverage=0.7,
        min_valid_readings=3,
        overtemperature_weight=1.0,
        door_freq_weight=0.12,
        busy_hour_door_freq_hr=15.0,
    )
    base.update(overrides)
    return ThermalStressConfig(**base)


def _event(cab: str, ts: float, temp: float, door: float, sales: float = 1.0) -> dict:
    return {
        "cabinet_id": cab,
        "store_id": "ST-0001",
        "zone_type": "chilled_fresh_0_4c",
        "event_ts": ts,
        "temp_value": temp,
        "temp_unit": "C",
        "humidity_value": 60.0,
        "door_open_freq_hr": door,
        "shelf_slots": [
            {"slot_id": "S01", "stock_qty": 2, "capacity": 10, "sales_2h": sales}
        ],
    }


class TestThermalStressRank(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = CabinetStreamGuard()
        self.service = ThermalStressRankService(_config())

    def _records(self, events, cutoff=10000.0):
        summary = self.guard.filter_stream(events, cutoff)
        by_cab: dict[str, list] = {}
        for rec in summary.accepted_records:
            by_cab.setdefault(rec.cabinet_id, []).append(rec)
        return by_cab

    def _resolved(self, records):
        return {id(rec): rec.raw_temp_value for rec in records}

    def test_door_anchor_starts_window_and_overtemp_integrated_until_cooldown(self) -> None:
        # t=0 开门（door>0），随后 6°C 持续超温（目标 4°C），t=600 回落到 3°C
        events = [
            _event("00419", 0, 3.0, 6.0),
            _event("00419", 300, 6.0, 6.0),
            _event("00419", 600, 6.0, 6.0),
            _event("00419", 900, 3.0, 2.0),
        ]
        records = self._records(events)["00419"]
        stress = self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records)
        )
        self.assertEqual(stress.door_open_epoch_sec, 0.0)
        self.assertTrue(stress.rankable)
        # 超温段从首个进入超温的区间起点（t=0 读点）开始，到 t=900 完全回落闭段；
        # 梯形积分：[0,300]=300，[300,600]=600，回落斜坡 [600,900]=300，合计 1200°C·s
        self.assertEqual(len(stress.overtemp_segments), 1)
        seg = stress.overtemp_segments[0]
        self.assertEqual(seg.start_epoch_sec, 0.0)
        self.assertEqual(seg.end_epoch_sec, 900.0)  # 在首个回落读点 t=900 处闭段
        self.assertAlmostEqual(seg.integrated_excess_c_sec, 1200.0, places=4)
        self.assertAlmostEqual(stress.integrated_overtemp_c_sec, 1200.0, places=4)
        self.assertEqual(stress.peak_temp_c, 6.0)
        # 门磁项 = 6 * 0.12 = 0.72；总分 = 1200 + 0.72
        self.assertAlmostEqual(stress.door_stress_component, 0.72, places=6)
        self.assertAlmostEqual(stress.thermal_stress_score, 1200.72, places=4)

    def test_busy_hour_returns_promptly_while_unrecovered_overtemp_still_counts(self) -> None:
        # 忙时窗口（门磁 20 >= 15）：cutoff 时柜温仍未回落，已观测超温必须保留
        events = [
            _event("00419", 0, 4.0, 20.0),
            _event("00419", 120, 8.0, 20.0),
            _event("00419", 240, 9.0, 18.0),
        ]
        records = self._records(events, cutoff=300.0)["00419"]
        stress = self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records)
        )
        self.assertTrue(stress.busy_hour_window)
        # 梯形积分：[0,120] 面积 (0+4)/2*120=240，[120,240] 面积 (4+5)/2*120=540；
        # cutoff 时柜温仍未回落，已观测超温 780°C·s 全部保留计入应力
        self.assertAlmostEqual(stress.integrated_overtemp_c_sec, 780.0, places=4)
        self.assertEqual(len(stress.overtemp_segments), 1)
        self.assertEqual(stress.overtemp_segments[0].end_epoch_sec, 240.0)
        self.assertTrue(stress.rankable)

    def test_out_of_order_events_block_ranking_but_stress_still_returned(self) -> None:
        events_in_order = [
            _event("00419", 0, 3.0, 5.0),
            _event("00419", 300, 7.0, 5.0),
            _event("00419", 600, 8.0, 5.0),
        ]
        shuffled = [events_in_order[0], events_in_order[2], events_in_order[1]]
        records = self._records(shuffled)["00419"]
        stress = self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records)
        )
        self.assertIn(QUALITY_OUT_OF_ORDER, stress.quality_codes)
        self.assertIn(QUALITY_INSUFFICIENT, stress.quality_codes)
        self.assertFalse(stress.rankable)
        # 乱序不阻断应力快照产出（忙时也要及时返回）
        self.assertGreater(stress.thermal_stress_score, 0.0)

    def test_reading_gap_exceeding_threshold_rejects_ranking(self) -> None:
        events = [
            _event("00419", 0, 3.0, 5.0),
            _event("00419", 300, 7.0, 5.0),
            _event("00419", 1200, 8.0, 5.0),  # 900s 断档 > 300s
        ]
        records = self._records(events)["00419"]
        stress = self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records)
        )
        self.assertIn(QUALITY_READING_GAP, stress.quality_codes)
        self.assertFalse(stress.rankable)
        self.assertEqual(len(stress.overtemp_segments), 1)

    def test_sparse_window_below_min_readings_rejected(self) -> None:
        events = [
            _event("00419", 0, 3.0, 5.0),
            _event("00419", 300, 7.0, 5.0),
        ]
        records = self._records(events)["00419"]
        stress = self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records)
        )
        self.assertIn(QUALITY_SPARSE_WINDOW, stress.quality_codes)
        self.assertFalse(stress.rankable)

    def test_door_freq_change_propagates_to_stress_and_urgency(self) -> None:
        events_a = [
            _event("00419", 0, 3.0, 4.0),
            _event("00419", 300, 3.5, 4.0),
            _event("00419", 600, 3.8, 4.0),
        ]
        events_b = [
            _event("00419", 0, 3.0, 16.0),  # 只改门磁频次
            _event("00419", 300, 3.5, 16.0),
            _event("00419", 600, 3.8, 16.0),
        ]
        recs_a = self._records(events_a)["00419"]
        recs_b = self._records(events_b)["00419"]
        stress_a = self.service.compute_cabinet_stress(
            "00419", recs_a, self._resolved(recs_a)
        )
        stress_b = self.service.compute_cabinet_stress(
            "00419", recs_b, self._resolved(recs_b)
        )
        self.assertNotEqual(
            stress_a.thermal_stress_score, stress_b.thermal_stress_score
        )
        self.assertAlmostEqual(
            stress_b.thermal_stress_score - stress_a.thermal_stress_score,
            (16.0 - 4.0) * 0.12,
            places=6,
        )
        self.assertFalse(stress_a.busy_hour_window)
        # 16 >= 15 忙时阈值
        self.assertTrue(stress_b.busy_hour_window)

    def test_sales_correction_invalidates_content_cache_and_recomputes(self) -> None:
        events = [
            _event("00419", 0, 3.0, 4.0, sales=5.0),
            _event("00419", 300, 7.0, 4.0, sales=5.0),
            _event("00419", 600, 8.0, 4.0, sales=5.0),
        ]
        records = self._records(events)["00419"]
        first = self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records), sales_fingerprint="v1"
        )
        second = self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records), sales_fingerprint="v1"
        )
        self.assertTrue(second.cache_hit)
        # 同一时刻销量更正 -> 指纹变化 -> 旧缓存失效，重算而非命中
        corrected = self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records), sales_fingerprint="v2-corrected"
        )
        self.assertFalse(corrected.cache_hit)
        self.assertEqual(first.thermal_stress_score, corrected.thermal_stress_score)

    def test_policy_invalidation_clears_stress_cache(self) -> None:
        events = [
            _event("00419", 0, 3.0, 4.0),
            _event("00419", 300, 7.0, 4.0),
            _event("00419", 600, 8.0, 4.0),
        ]
        records = self._records(events)["00419"]
        self.service.compute_cabinet_stress(
            "00419", records, self._resolved(records)
        )
        self.assertGreater(self.service.stress_cache_size, 0)
        cleared = self.service.invalidate_for_policy(_config(config_hash="hash-v2"))
        self.assertGreater(cleared, 0)
        self.assertEqual(self.service.stress_cache_size, 0)
        self.assertEqual(self.service.active_config_hash, "hash-v2")

    def test_store_ranking_orders_by_stress_and_parks_unrankable_last(self) -> None:
        from cold_vending_feats.thermal_stress_rank import CabinetThermalStress

        def _stress(cab: str, score: float, rankable: bool) -> CabinetThermalStress:
            return CabinetThermalStress(
                cabinet_id=cab,
                store_id="ST-0001",
                zone_type="chilled_fresh_0_4c",
                config_hash="hash-test",
                door_open_epoch_sec=0.0,
                target_temp_c=4.0,
                window_span_sec=600.0,
                valid_reading_count=3,
                overtemp_segments=(),
                integrated_overtemp_c_sec=score,
                peak_temp_c=8.0,
                max_excess_temp_c=4.0,
                door_open_freq_hr=4.0,
                door_stress_component=0.48,
                overtemperature_stress_component=score,
                thermal_stress_score=score,
                busy_hour_window=False,
                rankable=rankable,
                quality_codes=(QUALITY_OK,) if rankable else (QUALITY_INSUFFICIENT,),
            )

        ranking = self.service.rank_store_restock(
            "ST-0001",
            [
                _stress("00001", 10.0, True),
                _stress("00002", 80.0, True),
                _stress("00003", 999.0, False),  # 质量不足，应力再高也排末尾
            ],
            urgency_scores={"00001": 1.1, "00002": 2.2, "00003": 9.9},
        )
        self.assertEqual([e.cabinet_id for e in ranking.ranking], ["00002", "00001", "00003"])
        self.assertEqual(ranking.ranking[0].rank, 1)
        self.assertEqual(ranking.ranking[2].rank, 3)
        self.assertFalse(ranking.ranking[2].rankable)
        self.assertEqual(ranking.rankable_cabinet_count, 2)
        self.assertEqual(ranking.rejected_cabinet_count, 1)
        self.assertFalse(ranking.quality_gate_passed)
        self.assertEqual(ranking.ranking[0].restock_urgency_score, 2.2)

    def test_build_config_from_policy_payload(self) -> None:
        cfg = build_thermal_stress_config(
            {
                "zone_target_temp_c": {"chilled_fresh_0_4c": 2.0},
                "max_reading_gap_sec": 180,
                "thermal_min_window_coverage": 0.8,
                "thermal_door_freq_weight": 0.2,
                "busy_hour_door_freq_hr": 12.0,
            },
            "hash-policy",
        )
        self.assertEqual(cfg.config_hash, "hash-policy")
        self.assertEqual(cfg.max_reading_gap_sec, 180.0)
        self.assertEqual(cfg.min_window_coverage, 0.8)
        self.assertEqual(cfg.door_freq_weight, 0.2)
        self.assertEqual(cfg.busy_hour_door_freq_hr, 12.0)
        self.assertEqual(cfg.zone_target_temp_c["chilled_fresh_0_4c"], 2.0)


if __name__ == "__main__":
    unittest.main()
