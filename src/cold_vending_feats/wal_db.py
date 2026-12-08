"""SQLite WAL connection manager and schema bootstrap for cold_vending_feats."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator

SCHEMA_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS feature_schema_versions (
    version INTEGER PRIMARY KEY,
    schema_gen TEXT NOT NULL,
    policy_tag TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    dag_order_json TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    parent_version INTEGER,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policy_state_meta (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    active_version INTEGER NOT NULL,
    active_config_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feature_audit_ledger (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_id TEXT NOT NULL,
    cabinet_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    schema_gen TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    fallback_tier INTEGER NOT NULL,
    fallback_reason TEXT NOT NULL,
    truncated_future_count INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    prev_entry_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


class VendingWalDb:
    """Thread-safe SQLite WAL helper supporting explicit immediate transactions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_DDL)
        finally:
            conn.close()

    @contextmanager
    def immediate_tx(self) -> Iterator[sqlite3.Connection]:
        """Acquire a SQLite BEGIN IMMEDIATE write lock and commit or roll back cleanly."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_session(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only snapshot connection under WAL mode."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()
