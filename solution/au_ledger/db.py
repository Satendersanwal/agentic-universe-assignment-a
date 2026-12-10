"""
Database schema (SQLite).

    ingested_files   one row per input file ever ingested: content hash + per-file counters.
                     This is what makes re-running `ingest` a no-op.
    dispositions     the disposition catalogue (loaded from dispositions.csv).
    leads            current state of each lead. Identity = (workflow_id, phone_hash).
                     PII lives only inside `pii` (encrypted); `phone_hash` is the blind index.
    lead_rows        append-only audit trail: what happened to every lead row
                     (created / merged / rejected + reason). No PII.
    events           the interaction ledger: append-only, one row per unique event_id.
                     Events are NOT linked to leads at write time; linking is a JOIN at report
                     time, so an event that arrives before its lead starts counting as soon as
                     the lead exists, without ever editing the ledger.

Append-only is enforced by the database itself (triggers), not just by convention.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

DDL = """
CREATE TABLE IF NOT EXISTS ingested_files (
    file_key         TEXT PRIMARY KEY,          -- e.g. 'leads/motor_renewal/batch_001.csv'
    sha256           TEXT NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('leads', 'events')),
    drop_name        TEXT NOT NULL,
    ingested_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    lines_total      INTEGER NOT NULL DEFAULT 0, -- events: non-empty lines read
    malformed        INTEGER NOT NULL DEFAULT 0,
    duplicates       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dispositions (
    workflow_id  TEXT NOT NULL,
    code         TEXT NOT NULL,
    label        TEXT NOT NULL,
    is_terminal  INTEGER NOT NULL CHECK (is_terminal IN (0, 1)),
    is_success   INTEGER NOT NULL CHECK (is_success IN (0, 1)),
    PRIMARY KEY (workflow_id, code)
);

CREATE TABLE IF NOT EXISTS leads (
    lead_id       INTEGER PRIMARY KEY,
    workflow_id   TEXT NOT NULL,
    phone_hash    TEXT NOT NULL,                -- HMAC-SHA256 blind index of the canonical phone
    batch_id      TEXT NOT NULL,                -- batch of the FIRST valid row; never changes
    external_ref  TEXT NOT NULL,                -- schema field marked "reference": true
    attributes    TEXT NOT NULL,                -- JSON: non-PII normalised fields
    pii           BLOB NOT NULL,                -- Fernet-encrypted JSON of PII fields
    UNIQUE (workflow_id, phone_hash)
);

CREATE TABLE IF NOT EXISTS lead_rows (
    workflow_id  TEXT NOT NULL,
    batch_id     TEXT NOT NULL,
    row_number   INTEGER NOT NULL,
    outcome      TEXT NOT NULL CHECK (outcome IN ('created', 'merged', 'rejected')),
    reason       TEXT,                          -- rejection reason (rejected rows only)
    warnings     INTEGER NOT NULL DEFAULT 0,
    lead_id      INTEGER REFERENCES leads (lead_id),
    PRIMARY KEY (workflow_id, batch_id, row_number)
);

CREATE TABLE IF NOT EXISTS events (
    event_id          TEXT PRIMARY KEY,         -- dedupe key: first occurrence wins
    event_type        TEXT NOT NULL,
    workflow_id       TEXT,
    call_id           TEXT,
    occurred_epoch    REAL NOT NULL,            -- UTC seconds; IST is derived in queries
    phone_hash        TEXT,                     -- blind index; NULL if missing or invalid phone
    disposition_code  TEXT,
    payload           TEXT NOT NULL,            -- original payload JSON (no PII)
    source_file       TEXT NOT NULL,
    line_no           INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS events_link ON events (workflow_id, phone_hash);
CREATE INDEX IF NOT EXISTS events_call ON events (call_id, event_type);

CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events is an append-only ledger'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events is an append-only ledger'); END;
CREATE TRIGGER IF NOT EXISTS lead_rows_no_update BEFORE UPDATE ON lead_rows
BEGIN SELECT RAISE(ABORT, 'lead_rows is append-only'); END;
CREATE TRIGGER IF NOT EXISTS lead_rows_no_delete BEFORE DELETE ON lead_rows
BEGIN SELECT RAISE(ABORT, 'lead_rows is append-only'); END;
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # we manage transactions explicitly
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    # Bulk-load tuning. At the large scale (~300 MB) the time goes into random index inserts,
    # and SQLite's defaults (2 MB cache, checkpoint every 4 MB) roughly double it on a laptop.
    conn.execute("PRAGMA cache_size = -262144")        # 256 MB page cache
    conn.execute("PRAGMA wal_autocheckpoint = 16000")  # checkpoint about every 64 MB
    conn.execute("PRAGMA synchronous = NORMAL")        # a power cut can lose the last file, which is then re-ingested
    conn.execute("PRAGMA temp_store = MEMORY")         # report temp tables stay in RAM
    conn.executescript(DDL)
    return conn


def load_dispositions(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """The catalogue is configuration: replace it on every run so edits to the CSV apply."""
    with transaction(conn):
        conn.execute("DELETE FROM dispositions")
        conn.executemany(
            "INSERT INTO dispositions VALUES (:workflow_id, :code, :label, :is_terminal, :is_success)", rows)


class transaction:
    """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on any exception. One file = one transaction,
    so a crash mid-file leaves no trace and the next run simply redoes that file."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, *_):
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        return False
