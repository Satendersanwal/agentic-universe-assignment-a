"""
Ingestion of lead CSVs and event JSONL files into the database.

Idempotency, at two levels:
1. File level: every file is recorded in `ingested_files` with its SHA-256. A file whose key
   and hash were already ingested is skipped, so re-running `ingest` on a drop changes nothing
   (including the counters). The same file name with DIFFERENT content is refused loudly
   instead of being silently double-counted.
2. Record level: event_id is the events primary key, and (workflow_id, batch_id, row_number) is
   the lead_rows primary key, so even a bypassed file check can't create duplicates.

Each file is processed inside one transaction together with its `ingested_files` row:
either the whole file is applied or none of it.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .db import transaction
from .normalize import normalize_phone, parse_timestamp
from .pii import PiiVault
from .schema import WorkflowSchema, validate_row


class IngestError(RuntimeError):
    pass


@dataclass
class IngestSummary:
    files_ingested: list[str] = field(default_factory=list)
    files_skipped: list[str] = field(default_factory=list)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def drop_dirs(path: Path) -> list[Path]:
    """`path` is a drop (has leads/ or events/), or a folder of drops processed in name order."""
    if (path / "leads").is_dir() or (path / "events").is_dir():
        return [path]
    drops = sorted(p for p in path.iterdir() if p.is_dir() and ((p / "leads").is_dir() or (p / "events").is_dir()))
    if not drops:
        raise IngestError(f"{path} is not a drop folder (no leads/ or events/ inside)")
    return drops


def ingest_path(conn: sqlite3.Connection, path: Path, schemas: dict[str, WorkflowSchema],
                vault: PiiVault) -> IngestSummary:
    summary = IngestSummary()
    for drop in drop_dirs(path):
        # Leads first, then events. Order only matters for leads (first row wins the batch_id);
        # events are linked at report time, so they never depend on what has arrived yet.
        for wf_dir in sorted((drop / "leads").glob("*")) if (drop / "leads").is_dir() else []:
            schema = schemas.get(wf_dir.name)
            if schema is None:
                raise IngestError(f"no schema for workflow '{wf_dir.name}' ({wf_dir})")
            for csv_path in sorted(wf_dir.glob("*.csv")):
                key = f"leads/{wf_dir.name}/{csv_path.name}"
                _ingest_file(conn, key, csv_path, "leads", drop.name, summary,
                             lambda c, p=csv_path, s=schema: _ingest_leads(c, p, s, vault))
        for jsonl in sorted((drop / "events").glob("*.jsonl")) if (drop / "events").is_dir() else []:
            key = f"events/{jsonl.name}"
            _ingest_file(conn, key, jsonl, "events", drop.name, summary,
                         lambda c, p=jsonl, k=key: _ingest_events(c, p, k, vault))
    return summary


def _ingest_file(conn, key, path, kind, drop_name, summary, work) -> None:
    digest = sha256_of(path)
    seen = conn.execute("SELECT sha256 FROM ingested_files WHERE file_key = ?", (key,)).fetchone()
    if seen:
        if seen[0] != digest:
            raise IngestError(
                f"{key} was already ingested with different content. This looks like a different "
                f"dataset: run `pipeline.py reset` (or use another --db) before ingesting it.")
        summary.files_skipped.append(key)
        return
    with transaction(conn):
        try:
            counters = work(conn) or {}
        except UnicodeDecodeError as exc:  # raised inside the transaction, so it rolls back
            raise IngestError(f"{key} is not valid UTF-8: re-export it as UTF-8 and ingest again") from exc
        conn.execute(
            "INSERT INTO ingested_files (file_key, sha256, kind, drop_name, lines_total, malformed, duplicates) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, digest, kind, drop_name, counters.get("lines_total", 0), counters.get("malformed", 0),
             counters.get("duplicates", 0)))
    summary.files_ingested.append(key)


# ------------------------------------------------------------------ leads
def _ingest_leads(conn: sqlite3.Connection, path: Path, schema: WorkflowSchema, vault: PiiVault) -> dict:
    batch_id = path.stem
    pii_fields = set(schema.pii_fields)
    with open(path, newline="", encoding="utf-8-sig") as f:  # -sig: tolerate a UTF-8 BOM
        reader = csv.reader(f)
        headers = next(reader, [])
        columns = schema.map_headers(headers)
        row_number = 0
        for cells in reader:
            if all(not c.strip() for c in cells):
                continue  # blank rows are skipped and not counted
            row_number += 1
            raw = {name: (cells[idx] if idx < len(cells) else "") for idx, name in columns.items()}
            result = validate_row(schema, raw)
            if result.reason:
                conn.execute("INSERT INTO lead_rows VALUES (?, ?, ?, 'rejected', ?, 0, NULL)",
                             (schema.workflow_id, batch_id, row_number, result.reason))
                continue

            phone_hash = vault.blind_index(result.values[schema.phone_field])
            existing = conn.execute(
                "SELECT lead_id, attributes, pii FROM leads WHERE workflow_id = ? AND phone_hash = ?",
                (schema.workflow_id, phone_hash)).fetchone()
            if existing is None:
                merged = dict(result.values)
                outcome = "created"
            else:
                lead_id, attributes, token = existing
                merged = {**json.loads(attributes), **vault.decrypt(token)}
                # Later rows overwrite only the fields where they have a value (last write wins).
                merged.update({k: v for k, v in result.values.items() if v is not None})
                outcome = "merged"
            # Defaults apply after merging, to fields that are still null. Applying them on every
            # write is equivalent: a default is only ever replaced by a later non-null value.
            for fdef in schema.fields:
                if merged.get(fdef.name) is None and fdef.default is not None:
                    merged[fdef.name] = fdef.default

            attributes = json.dumps({k: v for k, v in merged.items() if k not in pii_fields}, sort_keys=True)
            token = vault.encrypt({k: v for k, v in merged.items() if k in pii_fields})
            ref = merged[schema.reference_field]
            if outcome == "created":
                lead_id = conn.execute(
                    "INSERT INTO leads (workflow_id, phone_hash, batch_id, external_ref, attributes, pii) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (schema.workflow_id, phone_hash, batch_id, ref, attributes, token)).lastrowid
            else:
                conn.execute("UPDATE leads SET external_ref = ?, attributes = ?, pii = ? WHERE lead_id = ?",
                             (ref, attributes, token, lead_id))
            conn.execute("INSERT INTO lead_rows VALUES (?, ?, ?, ?, NULL, ?, ?)",
                         (schema.workflow_id, batch_id, row_number, outcome, result.warnings, lead_id))
    return {}


# ------------------------------------------------------------------ events
def _ingest_events(conn: sqlite3.Connection, path: Path, key: str, vault: PiiVault) -> dict:
    """Malformed -> counted, skipped. Duplicate event_id -> counted, skipped. Everything else is
    appended to the ledger; orphan / unknown-disposition status is decided at report time."""
    counters = {"lines_total": 0, "malformed": 0, "duplicates": 0}
    rows = []
    with open(path, "rb") as f:  # bytes: a line with broken UTF-8 is one malformed line, not a crash
        for line_no, line in enumerate(f, start=1):
            if not line.strip():
                continue
            counters["lines_total"] += 1
            event = _parse_event(line)
            if event is None:
                counters["malformed"] += 1
                continue
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            phone = normalize_phone(event["phone"]) if isinstance(event.get("phone"), str) else None
            code = payload.get("disposition_code")
            rows.append((
                event["event_id"], str(event.get("event_type", "")), _str_or_none(event.get("workflow_id")),
                _str_or_none(event.get("call_id")), event["_ts"].timestamp(),
                vault.blind_index(phone) if phone else None,
                str(code) if code is not None else None,
                json.dumps(payload, ensure_ascii=False, sort_keys=True), key, line_no,
            ))
    # The primary key does the dedupe: the first occurrence of an event_id is inserted; every later
    # one (same file, another file or an earlier drop) is ignored, and counted as a duplicate.
    before = conn.total_changes
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (event_id) DO NOTHING", rows)
    counters["duplicates"] = len(rows) - (conn.total_changes - before)
    return counters


def _parse_event(line: bytes) -> dict | None:
    """Malformed = not valid JSON, not an object, no event_id, or (our call) no usable
    occurred_at: an event we can't place in time can't be reported on."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict) or not event.get("event_id"):
        return None
    ts = parse_timestamp(event.get("occurred_at"))
    if ts is None:
        return None
    event["event_id"] = str(event["event_id"])
    event["_ts"] = ts
    return event


def _str_or_none(value) -> str | None:
    return None if value is None else str(value)
