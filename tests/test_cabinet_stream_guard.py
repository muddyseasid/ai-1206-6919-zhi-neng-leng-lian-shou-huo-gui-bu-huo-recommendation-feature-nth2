import math
import unittest

from cold_vending_feats.cabinet_stream_guard import (
    CabinetStreamGuard,
    is_null_sentinel,
    parse_utc_epoch,
    preserve_cabinet_id,
)


class TestCabinetStreamGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = CabinetStreamGuard()

    def test_future_writeoff_events_strictly_truncated(self) -> None:
        cutoff = "2026-12-06T08:30:00+08:00"
        base_events = [
            {
                "cabinet_id": "00419",
                "store_id": "ST-0012",
                "event_ts": "2026-12-06T00:25:00Z",
                "temp_value": 2.4,
                "temp_unit": "C",
                "humidity_value": 64.0,
                "door_open_freq_hr": 8.0,
                "writeoff_sales_qty": 5,
                "return_qty": 0,
            },
            {
                "cabinet_id": "00419",
                "store_id": "ST-0012",
                "event_ts": "2026-12-06T08:35:00+08:00",
                "temp_value": 9.9,
                "temp_unit": "C",
                "humidity_value": 88.0,
                "door_open_freq_hr": 40.0,
                "writeoff_sales_qty": 99,
                "return_qty": 12,
            },
        ]
        mutated_events = [dict(base_events[0]), dict(base_events[1], writeoff_sales_qty=999, return_qty=55)]

        res_a = self.guard.filter_stream(base_events, cutoff)
        res_b = self.guard.filter_stream(mutated_events, cutoff)

        self.assertEqual(len(res_a.accepted_records), 1)
        self.assertEqual(len(res_a.truncated_future_records), 1)
        self.assertEqual(res_a.accepted_records[0], res_b.accepted_records[0])
        self.assertEqual(res_a.accepted_records[0].writeoff_sales_qty, 5.0)

    def test_leading_zero_cabinet_id_preserved_and_int_rejected(self) -> None:
        self.assertEqual(preserve_cabinet_id("00419"), "00419")
        self.assertEqual(preserve_cabinet_id("00082"), "00082")
        with self.assertRaises(ValueError):
            preserve_cabinet_id(419)

    def test_timezone_equivalence_z_and_plus8(self) -> None:
        utc_epoch = parse_utc_epoch("2026-12-06T00:30:00Z")
        bj_epoch = parse_utc_epoch("2026-12-06T08:30:00+08:00")
        self.assertAlmostEqual(utc_epoch, bj_epoch, places=6)

        res = self.guard.filter_stream(
            [
                {
                    "cabinet_id": "00105",
                    "event_ts": "2026-12-06T00:30:00Z",
                    "temp_value": 3.0,
                    "humidity_value": 60.0,
                    "door_open_freq_hr": 4.0,
                }
            ],
            cutoff_ts="2026-12-06T08:30:00+08:00",
        )
        self.assertEqual(len(res.accepted_records), 1)
        self.assertEqual(len(res.truncated_future_records), 0)

    def test_null_sentinels_separated_from_physical_zero(self) -> None:
        self.assertTrue(is_null_sentinel("-"))
        self.assertTrue(is_null_sentinel("N/A"))
        self.assertTrue(is_null_sentinel("离线"))
        self.assertTrue(is_null_sentinel(float("nan")))
        self.assertFalse(is_null_sentinel(0.0))

        res = self.guard.filter_stream(
            [
                {
                    "cabinet_id": "00419",
                    "event_ts": "2026-12-06T08:00:00+08:00",
                    "temp_value": 0.0,
                    "humidity_value": "未知",
                    "door_open_freq_hr": 0.0,
                }
            ],
            cutoff_ts="2026-12-06T08:30:00+08:00",
        )
        rec = res.accepted_records[0]
        self.assertEqual(rec.raw_temp_value, 0.0)
        self.assertEqual(rec.raw_door_signal, 0.0)
        self.assertIsNone(rec.raw_humidity_pct)
        self.assertIn("humidity_value", rec.sentinel_fields)
        self.assertNotIn("temp_value", rec.sentinel_fields)

    def test_latest_by_cabinet_selects_most_recent_pre_cutoff(self) -> None:
        res = self.guard.filter_stream(
            [
                {"cabinet_id": "00419", "event_ts": 1000, "temp_value": 2.1},
                {"cabinet_id": "00419", "event_ts": 1500, "temp_value": 2.9},
                {"cabinet_id": "00419", "event_ts": 2500, "temp_value": 9.9},
            ],
            cutoff_ts=2000,
        )
        latest = res.latest_by_cabinet()
        self.assertEqual(latest["00419"].raw_temp_value, 2.9)
        self.assertEqual(len(res.truncated_future_records), 1)

    def test_malformed_events_isolated_without_crashing(self) -> None:
        res = self.guard.filter_stream(
            [
                {"cabinet_id": "", "event_ts": 1000},
                {"cabinet_id": "00419", "event_ts": "not-a-time"},
                {"cabinet_id": "00420", "event_ts": 1000, "temp_value": math.inf},
            ],
            cutoff_ts=2000,
        )
        self.assertEqual(len(res.rejected_malformed_records), 2)
        self.assertEqual(len(res.accepted_records), 1)
        self.assertIsNone(res.accepted_records[0].raw_temp_value)
