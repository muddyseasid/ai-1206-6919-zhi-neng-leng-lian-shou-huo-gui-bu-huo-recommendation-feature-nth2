import json
from pathlib import Path
import tempfile
import unittest

from cold_vending_feats.vending_feat_audit import (
    GENESIS_HASH,
    AuditFrameEvent,
    VendingFeatAudit,
)
from cold_vending_feats.wal_db import VendingWalDb


class TestVendingFeatAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db = VendingWalDb(self.tmp_dir / "audit.sqlite3")
        self.audit = VendingFeatAudit(self.db, active_config_hash="cfg-hash-1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_hash_chain_links_and_verifies_cleanly(self) -> None:
        e1 = self.audit.record_frame(
            AuditFrameEvent("f1", "00419", "ST-0012", "v3", "cfg-hash-1", 1, "PRIMARY_HEALTHY", 0, {"t": 2.4})
        )
        e2 = self.audit.record_frame(
            AuditFrameEvent("f2", "00082", "ST-0088", "v3", "cfg-hash-1", 3, "TIER3_STORE_BASELINE", 1, {"t": -18.2})
        )
        self.assertEqual(e1.prev_entry_hash, GENESIS_HASH)
        self.assertEqual(e2.prev_entry_hash, e1.entry_hash)
        valid, broken = self.audit.verify_chain()
        self.assertTrue(valid)
        self.assertIsNone(broken)

    def test_tampered_row_detected_by_verify_chain(self) -> None:
        self.audit.record_frame(
            AuditFrameEvent("f1", "00419", "ST-0012", "v3", "cfg-hash-1", 1, "PRIMARY_HEALTHY", 0, {"t": 2.4})
        )
        self.audit.record_frame(
            AuditFrameEvent("f2", "00420", "ST-0012", "v3", "cfg-hash-1", 2, "TIER2_PEER_FALLBACK", 0, {"t": 2.5})
        )
        with self.db.immediate_tx() as conn:
            conn.execute("UPDATE feature_audit_ledger SET fallback_tier = 1 WHERE seq_id = 2")
        valid, broken = self.audit.verify_chain()
        self.assertFalse(valid)
        self.assertEqual(broken, 2)

    def test_atomic_os_replace_export_leaves_no_temp_files(self) -> None:
        self.audit.record_frame(
            AuditFrameEvent("f1", "00419", "ST-0012", "v3", "cfg-hash-1", 1, "PRIMARY_HEALTHY", 1, {"t": 2.3})
        )
        dest = self.tmp_dir / "snapshots" / "audit.json"
        info = self.audit.export_snapshot(dest)
        self.assertTrue(dest.is_file())
        self.assertEqual(info["total_entries"], 1)
        leftover_tmp = [p for p in dest.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftover_tmp, [])
        loaded = json.loads(dest.read_text(encoding="utf-8"))
        self.assertTrue(loaded["chain_valid"])
        self.assertEqual(loaded["entries"][0]["cabinet_id"], "00419")

    def test_summary_cache_hit_and_invalidation(self) -> None:
        self.audit.record_frame(
            AuditFrameEvent("f1", "00419", "ST-0012", "v3", "cfg-hash-1", 2, "TIER2_PEER_FALLBACK", 2, {})
        )
        s1 = self.audit.summarize()
        s2 = self.audit.summarize()
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)
        self.assertEqual(s2.total_truncated_future, 2)

        cleared = self.audit.invalidate_for_policy("cfg-hash-2")
        self.assertEqual(cleared, 1)
        s3 = self.audit.summarize()
        self.assertFalse(s3.cache_hit)
        self.assertEqual(s3.config_hash, "cfg-hash-2")

    def test_empty_ledger_verifies_valid_and_zero_counts(self) -> None:
        valid, broken = self.audit.verify_chain()
        self.assertTrue(valid)
        self.assertIsNone(broken)
        summary = self.audit.summarize()
        self.assertEqual(summary.total_entries, 0)

    def test_list_entries_respects_limit(self) -> None:
        for idx in range(5):
            self.audit.record_frame(
                AuditFrameEvent(f"f{idx}", f"0041{idx}", "ST-0012", "v3", "cfg-hash-1", 1, "PRIMARY_HEALTHY", 0, {})
            )
        rows = self.audit.list_entries(limit=3)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r.frame_id for r in rows], ["f0", "f1", "f2"])
