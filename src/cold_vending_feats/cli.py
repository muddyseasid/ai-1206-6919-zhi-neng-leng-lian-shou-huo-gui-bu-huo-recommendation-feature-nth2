"""Command-line interface for cold_vending_feats."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
from typing import Sequence

from .http_service import run_http_server
from .pipeline import ColdVendingFeaturePipeline, load_json_file
from .shelf_welford_stat import standardize_channel_values


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _make_pipeline(args: argparse.Namespace) -> ColdVendingFeaturePipeline:
    return ColdVendingFeaturePipeline(
        db_path=getattr(args, "db_path", None),
        policy_path=getattr(args, "policy_path", None),
        baselines_path=getattr(args, "baselines_path", None),
    )


def _cmd_demo(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    sample_file = _project_root() / "sample_data" / "cabinet_telemetry_stream.json"
    data = load_json_file(sample_file)
    result = pipeline.extract_restock_frames(
        events=data["telemetry_events"],
        cutoff_ts=data["cutoff_ts"],
        record_audit=True,
    )
    export_info = pipeline.export_audit_snapshot()
    print(json.dumps({"demo_result": result, "audit_export": export_info}, ensure_ascii=False, indent=2))
    return 0


def _cmd_degraded(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    outage_file = _project_root() / "sample_data" / "probe_outage_scenarios.json"
    drift_file = _project_root() / "sample_data" / "drift_eval_slices.json"
    outage_data = load_json_file(outage_file)
    drift_data = load_json_file(drift_file)

    frame_result = pipeline.extract_restock_frames(
        events=outage_data["outage_cases"],
        cutoff_ts=outage_data["cutoff_ts"],
        record_audit=True,
    )
    const_z, const_summary = standardize_channel_values(
        [1000004.0, 1000004.0, 1000004.0],
        "quiet_night_sales",
        pipeline.welford_stat.config,
    )
    drift_result = pipeline.evaluate_drift(drift_data)
    payload = {
        "degraded_probe_frames": frame_result,
        "zero_variance_check": {
            "standardized": list(const_z),
            "summary": asdict(const_summary),
        },
        "drift_eval": drift_result,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_frame(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    data = load_json_file(args.input)
    cutoff = args.cutoff_ts or data.get("cutoff_ts")
    events = data.get("telemetry_events") or data.get("outage_cases") or data.get("events") or []
    result = pipeline.extract_restock_frames(events=events, cutoff_ts=cutoff, record_audit=not args.no_audit)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_rank(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    data = load_json_file(args.input)
    cutoff = args.cutoff_ts or data.get("cutoff_ts")
    events = data.get("telemetry_events") or data.get("outage_cases") or data.get("events") or []
    result = pipeline.extract_restock_frames(
        events=events, cutoff_ts=cutoff, record_audit=not args.no_audit
    )
    payload = {
        "cutoff_epoch_sec": result["cutoff_epoch_sec"],
        "config_hash": result["config_hash"],
        "restock_rankings": result["restock_rankings"],
        "frames": [
            {
                "cabinet_id": f["cabinet_id"],
                "store_id": f["store_id"],
                "restock_rank": f["restock_rank"],
                "restock_urgency_score": f["restock_urgency_score"],
                "thermal_stress": f["thermal_stress"],
            }
            for f in result["frames"]
        ],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_policy(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    if args.publish:
        new_policy = load_json_file(args.publish)
        res = pipeline.publish_policy(
            policy_payload=new_policy,
            expected_version=args.expected_version,
            actor=args.actor,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.rollback is not None:
        res = pipeline.rollback_policy(
            target_version=args.rollback,
            expected_version=args.expected_version,
            actor=args.actor,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(pipeline.active_policy(), ensure_ascii=False, indent=2))
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    input_path = Path(args.input) if args.input else (_project_root() / "sample_data" / "drift_eval_slices.json")
    data = load_json_file(input_path)
    print(json.dumps(pipeline.evaluate_drift(data), ensure_ascii=False, indent=2))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    if args.export:
        print(json.dumps(pipeline.export_audit_snapshot(args.export), ensure_ascii=False, indent=2))
        return 0
    valid, broken_seq = pipeline.audit_ledger.verify_chain()
    summary = asdict(pipeline.audit_ledger.summarize())
    print(json.dumps({"chain_valid": valid, "broken_seq_id": broken_seq, "summary": summary}, ensure_ascii=False, indent=2))
    return 0 if valid else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    host = args.host or os.environ.get("COLD_VENDING_HOST", "127.0.0.1")
    port = int(args.port or os.environ.get("COLD_VENDING_PORT", "8000"))
    server = run_http_server(pipeline, host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cold_vending_feats", description="Cold vending feature engine CLI")
    parser.add_argument("--db-path", help="SQLite WAL file path")
    parser.add_argument("--policy-path", help="Initial policy JSON path")
    parser.add_argument("--baselines-path", help="Store and peer baselines JSON path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run standard telemetry demo and audit export").set_defaults(func=_cmd_demo)
    sub.add_parser("degraded", help="Run probe outage, zero-var, and drift degraded scenarios").set_defaults(func=_cmd_degraded)

    p_frame = sub.add_parser("frame", help="Extract restock feature frames from JSON stream")
    p_frame.add_argument("--input", required=True, help="Telemetry JSON file")
    p_frame.add_argument("--cutoff-ts", help="Override ISO-8601 or epoch cutoff timestamp")
    p_frame.add_argument("--no-audit", action="store_true", help="Skip audit ledger persistence")
    p_frame.set_defaults(func=_cmd_frame)

    p_rank = sub.add_parser(
        "rank", help="Rank store restock priority by post-door-open thermal stress"
    )
    p_rank.add_argument("--input", required=True, help="Telemetry JSON file")
    p_rank.add_argument("--cutoff-ts", help="Override ISO-8601 or epoch cutoff timestamp")
    p_rank.add_argument("--no-audit", action="store_true", help="Skip audit ledger persistence")
    p_rank.set_defaults(func=_cmd_rank)

    p_policy = sub.add_parser("policy", help="Inspect, publish, or rollback feature schema policy")
    p_policy.add_argument("--publish", help="Path to new policy JSON")
    p_policy.add_argument("--rollback", type=int, help="Target version to rollback to")
    p_policy.add_argument("--expected-version", type=int, default=1, help="Optimistic lock version")
    p_policy.add_argument("--actor", default="cli_operator", help="Operator identifier")
    p_policy.set_defaults(func=_cmd_policy)

    p_eval = sub.add_parser("eval", help="Run offline PSI, leakage, and cohort evaluation")
    p_eval.add_argument("--input", help="Evaluation slice JSON file")
    p_eval.set_defaults(func=_cmd_eval)

    p_audit = sub.add_parser("audit", help="Verify audit chain or export atomic JSON snapshot")
    p_audit.add_argument("--export", help="Destination snapshot JSON path")
    p_audit.set_defaults(func=_cmd_audit)

    p_serve = sub.add_parser("serve", help="Start standard-library HTTP API server")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.set_defaults(func=_cmd_serve)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
