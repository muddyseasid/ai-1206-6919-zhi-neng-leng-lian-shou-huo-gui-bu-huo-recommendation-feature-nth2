"""Ad-hoc verification of the six thermal-stress restock requirements (kept outside tests/)."""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cold_vending_feats.pipeline import ColdVendingFeaturePipeline

ROOT = Path(__file__).resolve().parents[1]


def build_pipeline(tmp: Path) -> ColdVendingFeaturePipeline:
    return ColdVendingFeaturePipeline(
        db_path=tmp / "verify.sqlite3",
        policy_path=ROOT / "configs" / "vending_feat_policy.json",
        baselines_path=ROOT / "configs" / "cabinet_baselines.json",
        audit_export_path=tmp / "audit.json",
    )


def base_events() -> list[dict]:
    # 同一门店两个柜，开门后多读点，含超温与回落
    common = {
        "store_id": "ST-777",
        "zone_key": "east-cbd",
        "cabinet_model": "CV-400Pro",
        "zone_type": "chilled_fresh_0_4c",
        "schema_gen": "v3",
        "temp_unit": "C",
        "humidity_value": 60.0,
    }
    return [
        {**common, "cabinet_id": "01001", "event_ts": 1000, "temp_value": 3.0,
         "door_open_freq_hr": 10.0, "shelf_slots": [
             {"slot_id": "S1", "stock_qty": 8, "capacity": 10, "sales_2h": 2}]},
        {**common, "cabinet_id": "01001", "event_ts": 1120, "temp_value": 7.0,
         "door_open_freq_hr": 10.0, "shelf_slots": [
             {"slot_id": "S1", "stock_qty": 7, "capacity": 10, "sales_2h": 3}]},
        {**common, "cabinet_id": "01001", "event_ts": 1240, "temp_value": 8.0,
         "door_open_freq_hr": 10.0, "shelf_slots": [
             {"slot_id": "S1", "stock_qty": 6, "capacity": 10, "sales_2h": 4}]},
        {**common, "cabinet_id": "01001", "event_ts": 1360, "temp_value": 3.0,
         "door_open_freq_hr": 8.0, "shelf_slots": [
             {"slot_id": "S1", "stock_qty": 5, "capacity": 10, "sales_2h": 5}]},
        {**common, "cabinet_id": "01002", "event_ts": 1000, "temp_value": 2.5,
         "door_open_freq_hr": 2.0, "shelf_slots": [
             {"slot_id": "S1", "stock_qty": 9, "capacity": 10, "sales_2h": 1}]},
        {**common, "cabinet_id": "01002", "event_ts": 1120, "temp_value": 3.0,
         "door_open_freq_hr": 2.0, "shelf_slots": [
             {"slot_id": "S1", "stock_qty": 9, "capacity": 10, "sales_2h": 1}]},
        {**common, "cabinet_id": "01002", "event_ts": 1240, "temp_value": 3.2,
         "door_open_freq_hr": 2.0, "shelf_slots": [
             {"slot_id": "S1", "stock_qty": 8, "capacity": 10, "sales_2h": 2}]},
    ]


def main() -> int:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        pipe = build_pipeline(tmp)

        print("== R1: 门店按开门后热应力排补货先后 ==")
        res = pipe.extract_restock_frames(base_events(), cutoff_ts=2000, record_audit=False)
        ranking = res["restock_rankings"][0]
        order = [e["cabinet_id"] for e in ranking["ranking"]]
        print("  ranking order:", order)
        assert order == ["01001", "01002"], order
        assert ranking["quality_gate_passed"] is True
        f1 = next(f for f in res["frames"] if f["cabinet_id"] == "01001")
        assert f1["restock_rank"] == 1
        print("  01001 stress:", f1["thermal_stress"]["thermal_stress_score"],
              "segments:", len(f1["thermal_stress"]["overtemp_segments"]))

        print("== R2: 忙时及时返回，回落前持续超温仍计入；乱序/断档质量门 ==")
        busy = base_events()[:4]
        busy = [dict(e, door_open_freq_hr=20.0) for e in busy]
        # 柜温不回落：最后读点仍 8°C
        busy[-1] = dict(busy[-1], temp_value=8.0)
        r_busy = pipe.extract_restock_frames(busy, cutoff_ts=1400, record_audit=False)
        ts = r_busy["frames"][0]["thermal_stress"]
        assert ts["busy_hour_window"] is True
        assert ts["integrated_overtemp_c_sec"] > 0
        print("  busy stress integral (unrecovered):", ts["integrated_overtemp_c_sec"])

        gap_events = [dict(e) for e in base_events() if e["cabinet_id"] == "01001"]
        gap_events[2] = dict(gap_events[2], event_ts=5000)  # 制造断档
        r_gap = pipe.extract_restock_frames(gap_events, cutoff_ts=6000, record_audit=False)
        tg = r_gap["frames"][0]["thermal_stress"]
        assert tg["rankable"] is False
        assert "READING_GAP_EXCEEDED" in tg["quality_codes"]
        assert "DATA_QUALITY_INSUFFICIENT" in tg["quality_codes"]
        print("  gap verdict:", tg["quality_codes"], "| stress still returned:",
              tg["thermal_stress_score"])

        shuffled = [gap_events[0], gap_events[2], gap_events[1]]
        shuffled = [dict(e, event_ts=ts0) for e, ts0 in zip(
            shuffled, [1000, 1240, 1120])]
        r_ooo = pipe.extract_restock_frames(shuffled, cutoff_ts=2000, record_audit=False)
        to = r_ooo["frames"][0]["thermal_stress"]
        assert to["rankable"] is False
        assert "OUT_OF_ORDER_EVENTS" in to["quality_codes"]
        print("  out-of-order verdict:", to["quality_codes"])

        print("== R3: 只改门磁频次，热应力与补货分跟着变 ==")
        low = pipe.extract_restock_frames(base_events(), cutoff_ts=2000, record_audit=False)
        high_events = [
            dict(e, door_open_freq_hr=(e["door_open_freq_hr"] + 12.0)) for e in base_events()
        ]
        high = pipe.extract_restock_frames(high_events, cutoff_ts=2000, record_audit=False)
        lo = next(f for f in low["frames"] if f["cabinet_id"] == "01002")
        hi = next(f for f in high["frames"] if f["cabinet_id"] == "01002")
        assert hi["thermal_stress"]["thermal_stress_score"] > lo["thermal_stress"]["thermal_stress_score"]
        assert hi["restock_urgency_score"] != lo["restock_urgency_score"]
        print("  urgency low->high:", lo["restock_urgency_score"], "->", hi["restock_urgency_score"])

        print("== R4: 同时刻销量更正，旧缓存失效并重算销量特征/补货分 ==")
        pipe2 = build_pipeline(tmp)
        first = pipe2.extract_restock_frames(base_events(), cutoff_ts=2000, record_audit=False)
        cache_before = pipe2.schema_bridge.cache_size
        stress_before = pipe2.thermal_stress.stress_cache_size
        corrected_events = [dict(e) for e in base_events()]
        for e in corrected_events:
            # 同一时刻（最新读点 1360）的货道销量更正
            if e["cabinet_id"] == "01001" and e["event_ts"] == 1360:
                e["shelf_slots"] = [
                    {"slot_id": "S1", "stock_qty": 2, "capacity": 10, "sales_2h": 99}]
        second = pipe2.extract_restock_frames(corrected_events, cutoff_ts=2000, record_audit=False)
        s1 = next(f for f in first["frames"] if f["cabinet_id"] == "01001")
        s2 = next(f for f in second["frames"] if f["cabinet_id"] == "01001")
        assert s1["total_sales_2h"] != s2["total_sales_2h"]
        assert s1["restock_urgency_score"] != s2["restock_urgency_score"]
        # 更正柜 01001 必须 miss 旧缓存重算；未变更的 01002 仍可命中
        assert s2["thermal_stress"]["cache_hit"] is False
        unchanged = next(f for f in second["frames"] if f["cabinet_id"] == "01002")
        assert unchanged["thermal_stress"]["cache_hit"] is True
        print("  total_sales:", s1["total_sales_2h"], "->", s2["total_sales_2h"])
        print("  urgency:", s1["restock_urgency_score"], "->", s2["restock_urgency_score"])
        print("  bridge cache before/stress before:", cache_before, stress_before)

        print("== R5: 门店可从特征帧核对结果 ==")
        frame = next(f for f in second["frames"] if f["cabinet_id"] == "01001")
        required = {"frame_id", "restock_rank", "restock_urgency_score", "thermal_stress",
                    "door_open_freq_hr", "total_sales_2h", "config_hash"}
        assert required <= set(frame.keys())
        ts_keys = {"door_open_epoch_sec", "overtemp_segments", "integrated_overtemp_c_sec",
                   "door_stress_component", "quality_codes", "rankable", "thermal_stress_score"}
        assert ts_keys <= set(frame["thermal_stress"].keys())
        print("  frame keys present; segment detail sample:",
              json.dumps(frame["thermal_stress"]["overtemp_segments"][0], ensure_ascii=False))

        print("== R6: 策略发布联动热应力缓存失效 ==")
        new_policy = json.loads((ROOT / "configs" / "vending_feat_policy.json").read_text())
        new_policy["policy_tag"] = "verify-reweight"
        new_policy["thermal_door_freq_weight"] = 0.3
        pub = pipe.publish_policy(new_policy, expected_version=1, actor="verify")
        assert "thermal_stress_rank" in pub["invalidated_modules"]
        assert pipe.thermal_stress.stress_cache_size == 0
        reweighted = pipe.extract_restock_frames(base_events(), cutoff_ts=2000, record_audit=False)
        rw = next(f for f in reweighted["frames"] if f["cabinet_id"] == "01001")
        assert rw["thermal_stress"]["door_stress_component"] != f1["thermal_stress"]["door_stress_component"]
        print("  invalidated:", pub["invalidated_modules"])
        print("  door component:", f1["thermal_stress"]["door_stress_component"],
              "->", rw["thermal_stress"]["door_stress_component"])

    print("\nALL REQUIREMENT CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
