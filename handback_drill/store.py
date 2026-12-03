"""Durable SQLite storage.

A commit is the drill's stand-in for a persistent receipt.  Restarting the
process or calling ``/api/admin/restart`` closes and reopens this file without
mutating its facts.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cabinets (
    code TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    old_generation INTEGER NOT NULL,
    new_generation INTEGER NOT NULL,
    lease_through_tick INTEGER NOT NULL,
    internal_online INTEGER NOT NULL DEFAULT 1,
    new_route_online INTEGER NOT NULL DEFAULT 1,
    switch_state TEXT NOT NULL DEFAULT 'NONE',
    switch_origin_tick INTEGER,
    switch_delivered_tick INTEGER,
    deactivation_receipt_id TEXT,
    updated_tick INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    cabinet TEXT,
    station TEXT,
    generation INTEGER,
    tick INTEGER NOT NULL,
    idempotency_key TEXT,
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    archive_code TEXT NOT NULL,
    title TEXT NOT NULL,
    required_cabinets TEXT NOT NULL,
    delivery_site TEXT NOT NULL,
    material_ready_tick INTEGER NOT NULL,
    deadline_tick INTEGER NOT NULL,
    patience_tick INTEGER,
    flexible_next_shift INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 100,
    status TEXT NOT NULL,
    assigned_station TEXT,
    idempotency_key TEXT NOT NULL,
    created_tick INTEGER NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS vouchers (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL UNIQUE,
    archive_code TEXT NOT NULL,
    station TEXT NOT NULL,
    generation INTEGER NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL,
    created_tick INTEGER NOT NULL,
    updated_tick INTEGER NOT NULL,
    completed_tick INTEGER
);

CREATE TABLE IF NOT EXISTS acceptances (
    id TEXT PRIMARY KEY,
    voucher_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    cabinet TEXT NOT NULL,
    station TEXT NOT NULL,
    generation INTEGER NOT NULL,
    receipt_id TEXT NOT NULL UNIQUE,
    tick INTEGER NOT NULL,
    UNIQUE(voucher_id, cabinet)
);

CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT,
    voucher_id TEXT,
    cabinet TEXT,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_tick INTEGER NOT NULL,
    resolved_tick INTEGER
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS image_snapshots (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    tick INTEGER NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ------------------------------------------------------------------
-- Reading room / cold-storage domain (sealed-index method)
-- ------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS readers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    library TEXT,
    identity_verified INTEGER NOT NULL DEFAULT 1,
    created_tick INTEGER NOT NULL DEFAULT 0
);

-- A cold record is the original item sealed in cold storage.  It is bound to
-- the cabinet receipts of one completed handover, but lives outside the
-- station business-image tables, so an image rewind cannot rewrite it.
CREATE TABLE IF NOT EXISTS cold_records (
    id TEXT PRIMARY KEY,                 -- 原件号 / file number
    archive_code TEXT NOT NULL,
    title TEXT NOT NULL,
    voucher_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    required_cabinets TEXT NOT NULL,     -- JSON list
    actual_acceptance TEXT NOT NULL,     -- JSON {cabinet: real acceptance tick}
    permissions TEXT NOT NULL,           -- JSON {reader_id: [directories]}
    directories TEXT NOT NULL,           -- JSON list of physical directories
    cold_accessible INTEGER NOT NULL DEFAULT 1,
    allow_beats INTEGER NOT NULL,
    cold_tick INTEGER NOT NULL,
    created_tick INTEGER NOT NULL
);

-- Immutable, sealed, clock-versioned index captured at handover.  Later
-- errata never mutates an existing version; a genuinely new re-open request
-- chases the sealed index out of the old archive and signs a NEW version.
CREATE TABLE IF NOT EXISTS sealed_indexes (
    id TEXT PRIMARY KEY,
    cold_record_id TEXT NOT NULL,
    voucher_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    clock_version TEXT NOT NULL,
    acceptance_snapshot TEXT NOT NULL,   -- JSON {cabinet: tick}
    errata_applied TEXT NOT NULL,        -- JSON list of erratum ids
    completion_tick INTEGER NOT NULL,
    cold_tick INTEGER NOT NULL,
    allow_beats INTEGER NOT NULL,
    reading_deadline INTEGER NOT NULL,
    supersedes TEXT,
    sealed_tick INTEGER NOT NULL,
    UNIQUE(cold_record_id, version)
);

CREATE TABLE IF NOT EXISTS errata (
    id TEXT PRIMARY KEY,
    cold_record_id TEXT NOT NULL,
    voucher_id TEXT NOT NULL,
    cabinet TEXT NOT NULL,
    corrected_tick INTEGER NOT NULL,
    reason TEXT,
    published_tick INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    supersedes TEXT,
    clock_version TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS reading_orders (
    id TEXT PRIMARY KEY,
    reader_id TEXT NOT NULL,
    cold_record_id TEXT NOT NULL,
    real_order_id TEXT,
    requested_scope TEXT NOT NULL,       -- JSON list of directories
    created_tick INTEGER NOT NULL,
    status TEXT NOT NULL,                -- open / refused / slip_signed / partially_served / served / revoked / waiting
    sealed_index_id TEXT,
    short_slip_id TEXT,
    adjudication TEXT,
    note TEXT
);

-- A short reading slip keeps the promise sealed at the tick it was signed.
-- Its [valid_from, valid_through] window is frozen and never widened.
CREATE TABLE IF NOT EXISTS short_slips (
    id TEXT PRIMARY KEY,
    reading_order_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    cold_record_id TEXT NOT NULL,
    sealed_index_id TEXT NOT NULL,
    scope TEXT NOT NULL,                 -- JSON list of directories
    signed_tick INTEGER NOT NULL,
    valid_from_tick INTEGER NOT NULL,
    valid_through_tick INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' -- active / used / expired / revoked
);

-- Each physical cold-storage trip can only return one directory.  A reading
-- receipt records what a reader actually read, and when.
CREATE TABLE IF NOT EXISTS reading_receipts (
    id TEXT PRIMARY KEY,
    reading_order_id TEXT NOT NULL,
    short_slip_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    cold_record_id TEXT NOT NULL,
    sealed_index_id TEXT NOT NULL,
    directory TEXT NOT NULL,
    requested_scope TEXT NOT NULL,
    fetched_tick INTEGER NOT NULL,
    read_tick INTEGER NOT NULL,
    served_offline INTEGER NOT NULL DEFAULT 0,
    UNIQUE(short_slip_id, directory)
);

CREATE TABLE IF NOT EXISTS adjudications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reading_order_id TEXT,
    cold_record_id TEXT NOT NULL,
    sealed_index_id TEXT,
    tick INTEGER NOT NULL,
    effective_acceptance TEXT NOT NULL,  -- JSON {cabinet: tick}
    completion_tick INTEGER NOT NULL,
    cold_tick INTEGER NOT NULL,
    reading_deadline INTEGER NOT NULL,
    in_cold INTEGER NOT NULL,
    within_allowed_beats INTEGER NOT NULL,
    cold_accessible INTEGER NOT NULL,
    viewable INTEGER NOT NULL,
    reason TEXT NOT NULL,
    clock_version TEXT NOT NULL,
    reading_order_status TEXT
);

-- An explicit revocation of one reader's access to one cold record.  It
-- outranks an active short slip: even while the record stays in cold storage
-- and openable for others, this reader must not be served.
CREATE TABLE IF NOT EXISTS revocations (
    reader_id TEXT NOT NULL,
    cold_record_id TEXT NOT NULL,
    tick INTEGER NOT NULL,
    reason TEXT,
    PRIMARY KEY(reader_id, cold_record_id)
);
"""


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self) -> None:
        with self.lock:
            self.conn.executescript(SCHEMA)

    def reopen(self) -> None:
        """Close and reopen the database, simulating a process restart."""
        with self.lock:
            try:
                self.conn.close()
            finally:
                self.conn = sqlite3.connect(
                    self.path, check_same_thread=False, isolation_level=None
                )
                self.conn.row_factory = sqlite3.Row
                self.conn.execute("PRAGMA foreign_keys=ON")
                self._init_schema()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, tuple(params))
            return cur

    @contextmanager
    def transaction(self):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, tuple(params)).fetchone()

    def query_all(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return list(self.conn.execute(sql, tuple(params)).fetchall())

    def meta_get(self, key: str, default: Any = None) -> Any:
        row = self.query_one("SELECT value FROM meta WHERE key=?", (key,))
        if row is None:
            return default
        return json.loads(row["value"])

    def meta_set(self, key: str, value: Any) -> None:
        self.execute(
            """
            INSERT INTO meta(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, json.dumps(value, ensure_ascii=False, sort_keys=True)),
        )

    def event(self, kind: str, payload: dict[str, Any] | None = None, tick: int | None = None) -> None:
        if tick is None:
            tick = int(self.meta_get("tick", 0))
        self.execute(
            "INSERT INTO events(tick, kind, payload) VALUES(?, ?, ?)",
            (tick, kind, json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)),
        )

    def events(self) -> list[dict[str, Any]]:
        rows = self.query_all("SELECT * FROM events ORDER BY id")
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            result.append(item)
        return result
