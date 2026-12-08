"""Pure standard-library HTTP JSON API server for cold_vending_feats."""

from __future__ import annotations

from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from typing import Any
from urllib.parse import urlparse

from .cabinet_feat_vault import FeatureDagCycleError, StalePolicyVersionError
from .pipeline import ColdVendingFeaturePipeline
from .shelf_welford_stat import standardize_channel_values

ROUTE_MANIFEST: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "description": "Service liveness and active config_hash"},
    {"method": "GET", "path": "/routes", "description": "Registered HTTP API routes"},
    {"method": "GET", "path": "/api/policy/active", "description": "Active schema version metadata"},
    {"method": "GET", "path": "/api/policy/versions", "description": "Full schema version history"},
    {"method": "GET", "path": "/api/audit/entries", "description": "Recent hash-chained audit entries"},
    {"method": "GET", "path": "/api/audit/summary", "description": "Audit digest and chain integrity"},
    {"method": "POST", "path": "/api/frames/extract", "description": "End-to-end restock feature extraction"},
    {"method": "POST", "path": "/api/schema/bridge", "description": "Bridge single raw telemetry payload"},
    {"method": "POST", "path": "/api/features/welford", "description": "Single-pass Welford standardization"},
    {"method": "POST", "path": "/api/probe/resolve", "description": "Probe OOD gate and 3-tier fallback"},
    {"method": "POST", "path": "/api/batch/pack", "description": "Batch-invariant shelf padding and pooling"},
    {"method": "POST", "path": "/api/restock/rank", "description": "Post-door-open thermal stress restock ranking with data-quality gate"},
    {"method": "POST", "path": "/api/policy/publish", "description": "Publish new feature schema version"},
    {"method": "POST", "path": "/api/policy/rollback", "description": "Rollback to an earlier schema version"},
    {"method": "POST", "path": "/api/audit/export", "description": "Atomic os.replace audit JSON export"},
    {"method": "POST", "path": "/api/eval/drift", "description": "Offline PSI, leakage, and cohort evaluation"},
)


def make_handler_class(pipeline: ColdVendingFeaturePipeline) -> type[BaseHTTPRequestHandler]:
    """Bind a pipeline instance into a ThreadingHTTPServer request handler class."""

    class ColdVendingHandler(BaseHTTPRequestHandler):
        server_version = "ColdVendingFeats/0.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length_hdr = self.headers.get("Content-Length", "0")
            try:
                length = int(length_hdr)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("Request JSON body must be an object")
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/healthz":
                active = pipeline.active_policy()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "cold_vending_feats",
                        "policy_version": active["version"],
                        "schema_gen": active["schema_gen"],
                        "config_hash": active["config_hash"],
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_MANIFEST)})
                return
            if path == "/api/policy/active":
                self._send_json(HTTPStatus.OK, pipeline.active_policy())
                return
            if path == "/api/policy/versions":
                versions = [
                    {
                        "version": v.version,
                        "schema_gen": v.schema_gen,
                        "policy_tag": v.policy_tag,
                        "config_hash": v.config_hash,
                        "is_active": v.is_active,
                        "parent_version": v.parent_version,
                        "action": v.action,
                        "actor": v.actor,
                        "created_at": v.created_at,
                    }
                    for v in pipeline.vault.list_versions()
                ]
                self._send_json(HTTPStatus.OK, {"versions": versions})
                return
            if path == "/api/audit/entries":
                entries = [asdict(e) for e in pipeline.audit_ledger.list_entries(limit=200)]
                self._send_json(HTTPStatus.OK, {"entries": entries})
                return
            if path == "/api/audit/summary":
                summary = pipeline.audit_ledger.summarize()
                self._send_json(HTTPStatus.OK, asdict(summary))
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_JSON", "detail": str(exc)})
                return

            try:
                if path == "/api/frames/extract":
                    events = body.get("telemetry_events") or body.get("events") or []
                    cutoff_ts = body.get("cutoff_ts")
                    record_audit = bool(body.get("record_audit", True))
                    res = pipeline.extract_restock_frames(events, cutoff_ts, record_audit=record_audit)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/schema/bridge":
                    res = pipeline.schema_bridge.bridge_record(
                        cabinet_id=str(body.get("cabinet_id", "00000")),
                        source_schema_gen=str(body.get("schema_gen", "v3")),
                        raw_temp_value=body.get("raw_temp_value"),
                        temp_unit=str(body.get("temp_unit", "C")),
                        raw_humidity_pct=body.get("raw_humidity_pct"),
                        raw_door_signal=body.get("raw_door_signal"),
                        door_signal_key=str(body.get("door_signal_key", "door_open_freq_hr")),
                        shelf_slots=body.get("shelf_slots") or (),
                        expected_config_hash=body.get("expected_config_hash"),
                    )
                    self._send_json(HTTPStatus.OK, asdict(res))
                    return

                if path == "/api/features/welford":
                    values = [float(x) for x in (body.get("values") or [])]
                    ch = str(body.get("channel_name", "sales_2h"))
                    z_vals, summary = standardize_channel_values(values, ch, pipeline.welford_stat.config)
                    self._send_json(
                        HTTPStatus.OK,
                        {"standardized": list(z_vals), "summary": asdict(summary)},
                    )
                    return

                if path == "/api/probe/resolve":
                    res = pipeline.outage_mux.resolve_probe(
                        cabinet_id=str(body.get("cabinet_id", "00000")),
                        store_id=str(body.get("store_id", "ST-UNKNOWN")),
                        zone_key=str(body.get("zone_key", "default-zone")),
                        cabinet_model=str(body.get("cabinet_model", "CV-Generic")),
                        zone_type=str(body.get("zone_type", "chilled_fresh_0_4c")),
                        primary_temp_c=body.get("primary_temp_c"),
                        primary_humidity_pct=body.get("primary_humidity_pct"),
                        event_epoch_sec=float(body.get("event_epoch_sec", 0.0)),
                        cutoff_epoch_sec=float(body.get("cutoff_epoch_sec", 0.0)),
                    )
                    self._send_json(HTTPStatus.OK, asdict(res))
                    return

                if path == "/api/batch/pack":
                    from .restock_batch_pack import CabinetShelfInput

                    items = [
                        CabinetShelfInput(
                            cabinet_id=str(item["cabinet_id"]),
                            shelf_rows=tuple(tuple(float(v) for v in row) for row in item["shelf_rows"]),
                            slot_urgency_logits=tuple(float(v) for v in item["slot_urgency_logits"]),
                            probe_confidence=float(item.get("probe_confidence", 1.0)),
                            temp_deviation_c=float(item.get("temp_deviation_c", 0.0)),
                            thermal_stress_score=float(item.get("thermal_stress_score", 0.0)),
                            thermal_stress_weight=float(item.get("thermal_stress_weight", 0.18)),
                        )
                        for item in (body.get("cabinets") or [])
                    ]
                    packed = pipeline.batch_packer.pack_batch(items, pad_to_slots=body.get("pad_to_slots"))
                    max_diff = pipeline.batch_packer.max_single_vs_batch_diff(items)
                    out = asdict(packed)
                    out["batch_invariance_max_diff"] = max_diff
                    self._send_json(HTTPStatus.OK, out)
                    return

                if path == "/api/restock/rank":
                    events = body.get("telemetry_events") or body.get("events") or []
                    cutoff_ts = body.get("cutoff_ts")
                    record_audit = bool(body.get("record_audit", False))
                    res = pipeline.extract_restock_frames(
                        events, cutoff_ts, record_audit=record_audit
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "config_hash": res["config_hash"],
                            "cutoff_epoch_sec": res["cutoff_epoch_sec"],
                            "restock_rankings": res["restock_rankings"],
                            "frames": [
                                {
                                    "frame_id": f["frame_id"],
                                    "cabinet_id": f["cabinet_id"],
                                    "store_id": f["store_id"],
                                    "restock_rank": f["restock_rank"],
                                    "restock_urgency_score": f["restock_urgency_score"],
                                    "door_open_freq_hr": f["door_open_freq_hr"],
                                    "total_sales_2h": f["total_sales_2h"],
                                    "thermal_stress": f["thermal_stress"],
                                }
                                for f in res["frames"]
                            ],
                        },
                    )
                    return

                if path == "/api/policy/publish":
                    res = pipeline.publish_policy(
                        policy_payload=body.get("policy") or {},
                        expected_version=int(body["expected_version"]),
                        actor=str(body.get("actor", "api_operator")),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/policy/rollback":
                    res = pipeline.rollback_policy(
                        target_version=int(body["target_version"]),
                        expected_version=int(body["expected_version"]),
                        actor=str(body.get("actor", "api_operator")),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/audit/export":
                    res = pipeline.export_audit_snapshot(body.get("target_path"))
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/eval/drift":
                    res = pipeline.evaluate_drift(body)
                    self._send_json(HTTPStatus.OK, res)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
            except StalePolicyVersionError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": exc.code,
                        "expected_version": exc.expected_version,
                        "actual_version": exc.actual_version,
                        "detail": str(exc),
                    },
                )
            except FeatureDagCycleError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": exc.code,
                        "cycle_path": list(exc.cycle_path),
                        "detail": str(exc),
                    },
                )
            except (KeyError, TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "BAD_REQUEST", "detail": str(exc)})

    return ColdVendingHandler


def run_http_server(
    pipeline: ColdVendingFeaturePipeline,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """Create and bind a ThreadingHTTPServer ready for serve_forever()."""
    handler_cls = make_handler_class(pipeline)
    return ThreadingHTTPServer((host, int(port)), handler_cls)
