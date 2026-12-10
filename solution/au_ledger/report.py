"""
Builds the five report files from the database. All aggregation happens in SQL.

The core is a chain of steps (BUILD_STEPS) that turns the raw ledger into per-call facts:

    linked     non-override events whose (workflow_id, phone_hash) matches a lead
    call_lead  call_id -> lead, taken from those linked events
    ev         all linked events = linked + overrides linked through their call_id
    effective  per call: latest valid override, else latest valid set (ties: later ingested)
    facts      one row per counted call: lead, IST date, connected?, telephony_failed?, effective code
    lead_view  one row per lead: counts, bucket, current disposition, ever_success

Orphans and unknown dispositions are never stored as such: they are whatever the JOINs don't
match right now, which is why reports always reflect everything ingested so far.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from .normalize import mask_phone
from .pii import PiiVault
from .schema import WorkflowSchema

IST_OFFSET_S = 19800  # +05:30

# Each step is materialised once into a TEMP table (dropped when the connection closes),
# so the four reports share the work instead of recomputing the whole chain.
BUILD_STEPS = [
    # Non-override events linked to a lead by (workflow_id, phone blind index).
    """CREATE TEMP TABLE linked AS
       SELECT e.rowid AS rid, e.event_type, e.call_id, e.occurred_epoch, e.disposition_code,
              l.lead_id, l.workflow_id
       FROM events e
       JOIN leads l ON l.workflow_id = e.workflow_id AND l.phone_hash = e.phone_hash
       WHERE e.event_type <> 'disposition.override'""",
    # call -> lead, from the call's linked events; overrides (no phone) link through this.
    """CREATE TEMP TABLE call_lead AS
       SELECT call_id, MIN(lead_id) AS lead_id, MIN(workflow_id) AS workflow_id
       FROM linked WHERE call_id IS NOT NULL GROUP BY call_id""",
    """CREATE TEMP TABLE ev AS
       SELECT * FROM linked
       UNION ALL
       SELECT e.rowid, e.event_type, e.call_id, e.occurred_epoch, e.disposition_code,
              cl.lead_id, cl.workflow_id
       FROM events e JOIN call_lead cl ON cl.call_id = e.call_id
       WHERE e.event_type = 'disposition.override'""",
    "CREATE INDEX temp.ev_call ON ev (call_id)",
    # Effective disposition per call: latest valid override, else latest valid set.
    """CREATE TEMP TABLE effective AS
       SELECT call_id, code, is_terminal, is_success FROM (
           SELECT ev.call_id, ev.disposition_code AS code, d.is_terminal, d.is_success,
                  ROW_NUMBER() OVER (
                      PARTITION BY ev.call_id
                      ORDER BY ev.event_type = 'disposition.override' DESC, ev.occurred_epoch DESC, ev.rid DESC
                  ) AS rn
           FROM ev JOIN dispositions d ON d.workflow_id = ev.workflow_id AND d.code = ev.disposition_code
           WHERE ev.event_type IN ('disposition.set', 'disposition.override'))
       WHERE rn = 1""",
    # One row per counted call (= has a linked call.initiated).
    f"""CREATE TEMP TABLE facts AS
       SELECT c.call_id, c.lead_id, c.workflow_id, c.initiated_epoch,
              date(c.initiated_epoch + {IST_OFFSET_S}, 'unixepoch') AS ist_date,
              c.connected, c.tel_failed, f.code AS eff_code,
              COALESCE(f.is_terminal, 0) AS is_terminal, COALESCE(f.is_success, 0) AS is_success
       FROM (
           SELECT call_id,
                  MIN(CASE WHEN event_type = 'call.initiated' THEN lead_id END) AS lead_id,
                  MIN(CASE WHEN event_type = 'call.initiated' THEN workflow_id END) AS workflow_id,
                  MIN(CASE WHEN event_type = 'call.initiated' THEN occurred_epoch END) AS initiated_epoch,
                  MAX(event_type = 'call.connected') AS connected,
                  MAX(event_type = 'call.telephony_failed') AS tel_failed
           FROM ev WHERE call_id IS NOT NULL GROUP BY call_id
       ) c
       LEFT JOIN effective f ON f.call_id = c.call_id
       WHERE c.initiated_epoch IS NOT NULL""",
    # Per-lead aggregates, materialised with a primary key so the LEFT JOINs below are index
    # lookups (as CTEs, SQLite re-evaluated them per lead: quadratic at 140k leads).
    """CREATE TEMP TABLE lead_stats (lead_id INTEGER PRIMARY KEY, total_calls, connected_calls,
                                     failed_calls, any_terminal, ever_success, last_call_epoch)""",
    """INSERT INTO lead_stats
       SELECT lead_id, COUNT(*), SUM(connected), SUM(tel_failed), MAX(is_terminal),
              MAX(is_success), MAX(initiated_epoch)
       FROM facts GROUP BY lead_id""",
    "CREATE TEMP TABLE lead_current (lead_id INTEGER PRIMARY KEY, eff_code)",
    """INSERT INTO lead_current
       SELECT lead_id, eff_code FROM (
           SELECT lead_id, eff_code,
                  ROW_NUMBER() OVER (PARTITION BY lead_id ORDER BY initiated_epoch DESC, call_id DESC) AS rn
           FROM facts WHERE eff_code IS NOT NULL)
       WHERE rn = 1""",
    # One row per lead: counts, bucket (first matching rule wins), current disposition.
    """CREATE TEMP TABLE lead_view AS
       SELECT l.lead_id, l.workflow_id, l.external_ref, l.batch_id, l.pii,
              COALESCE(s.total_calls, 0) AS total_calls, COALESCE(s.connected_calls, 0) AS connected_calls,
              CASE
                  WHEN s.total_calls IS NULL THEN 'yet_to_reach_out'
                  WHEN s.any_terminal = 1 THEN 'completed'
                  WHEN s.failed_calls = s.total_calls THEN 'in_progress_telephony_failed'
                  ELSE 'in_progress_dialed'
              END AS bucket,
              s.last_call_epoch, c.eff_code AS current_disposition, COALESCE(s.ever_success, 0) AS ever_success
       FROM leads l
       LEFT JOIN lead_stats s ON s.lead_id = l.lead_id
       LEFT JOIN lead_current c ON c.lead_id = l.lead_id""",
]

BATCH_SUMMARY = """
SELECT workflow_id, batch_id, COUNT(*),
       SUM(bucket = 'yet_to_reach_out'), SUM(bucket = 'in_progress_telephony_failed'),
       SUM(bucket = 'in_progress_dialed'), SUM(bucket = 'completed')
FROM lead_view GROUP BY workflow_id, batch_id ORDER BY workflow_id, batch_id
"""

DAILY_OVERVIEW = """
SELECT workflow_id, ist_date, COUNT(*), SUM(connected),
       COUNT(DISTINCT CASE WHEN is_success = 1 THEN lead_id END)
FROM facts GROUP BY workflow_id, ist_date ORDER BY workflow_id, ist_date
"""

LEAD_REPORT = f"""
SELECT workflow_id, external_ref, batch_id, pii, bucket, total_calls, connected_calls,
       CASE WHEN last_call_epoch IS NULL THEN ''
            ELSE strftime('%Y-%m-%dT%H:%M:%S', last_call_epoch + {IST_OFFSET_S}, 'unixepoch') || '+05:30' END,
       COALESCE(current_disposition, ''), ever_success
FROM lead_view ORDER BY workflow_id, external_ref, lead_id
"""

REJECTIONS = """
SELECT workflow_id, batch_id, row_number, reason FROM lead_rows
WHERE outcome = 'rejected' ORDER BY workflow_id, batch_id, row_number
"""

QUALITY_COUNTS = """
SELECT
    (SELECT COUNT(*) FROM events) - (SELECT COUNT(*) FROM ev) AS orphan_events,
    (SELECT COUNT(*) FROM ev
     WHERE ev.event_type IN ('disposition.set', 'disposition.override')
       AND NOT EXISTS (SELECT 1 FROM dispositions d
                       WHERE d.workflow_id = ev.workflow_id AND d.code = ev.disposition_code)
    ) AS unknown_disposition_events
"""


def build_views(conn: sqlite3.Connection) -> None:
    for name in ("lead_view", "lead_current", "lead_stats", "facts", "effective", "ev", "call_lead", "linked"):
        conn.execute(f"DROP TABLE IF EXISTS temp.{name}")
    for sql in BUILD_STEPS:
        conn.execute(sql)


def _bool(v) -> str:
    return "true" if v else "false"


def _write_csv(path: Path, header: list[str], rows) -> int:
    count = 0
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(header)
        for row in rows:
            writer.writerow(row)
            count += 1
    return count


def write_reports(conn: sqlite3.Connection, out: Path, schemas: dict[str, WorkflowSchema],
                  vault: PiiVault) -> dict[str, int]:
    out.mkdir(parents=True, exist_ok=True)
    build_views(conn)
    written = {}

    written["batch_summary.csv"] = _write_csv(
        out / "batch_summary.csv",
        ["workflow_id", "batch_id", "total_leads", "yet_to_reach_out", "in_progress_telephony_failed",
         "in_progress_dialed", "completed"],
        conn.execute(BATCH_SUMMARY))

    written["daily_overview.csv"] = _write_csv(
        out / "daily_overview.csv",
        ["workflow_id", "date", "total_calls", "connected_calls", "connectivity_rate", "success_leads"],
        ((wf, day, total, connected, f"{connected / total:.4f}", success)
         for wf, day, total, connected, success in conn.execute(DAILY_OVERVIEW)))

    def lead_rows():
        for wf, ref, batch, token, bucket, total, connected, last_at, disp, success in conn.execute(LEAD_REPORT):
            phone = vault.decrypt(token)[schemas[wf].phone_field]  # decrypted only to mask it
            yield wf, ref, batch, mask_phone(phone), bucket, total, connected, last_at, disp, _bool(success)

    written["lead_report.csv"] = _write_csv(
        out / "lead_report.csv",
        ["workflow_id", "external_ref", "batch_id", "phone_masked", "bucket", "total_calls", "connected_calls",
         "last_call_at", "current_disposition", "ever_success"],
        lead_rows())

    written["rejections.csv"] = _write_csv(
        out / "rejections.csv", ["workflow_id", "batch_id", "row_number", "reason"], conn.execute(REJECTIONS))

    quality = data_quality(conn)
    (out / "data_quality.json").write_text(json.dumps(quality, indent=2) + "\n", encoding="utf-8")
    written["data_quality.json"] = 1
    return written


def data_quality(conn: sqlite3.Connection) -> dict:
    rows_total, rejected, merged, warnings = conn.execute(
        "SELECT COUNT(*), SUM(outcome = 'rejected'), SUM(outcome = 'merged'), "
        "SUM(CASE WHEN outcome <> 'rejected' THEN warnings ELSE 0 END) FROM lead_rows").fetchone()
    by_reason = dict(conn.execute(
        "SELECT reason, COUNT(*) FROM lead_rows WHERE outcome = 'rejected' GROUP BY reason ORDER BY reason"))
    lines, malformed, duplicates = conn.execute(
        "SELECT COALESCE(SUM(lines_total), 0), COALESCE(SUM(malformed), 0), COALESCE(SUM(duplicates), 0) "
        "FROM ingested_files WHERE kind = 'events'").fetchone()
    orphans, unknown = conn.execute(QUALITY_COUNTS).fetchone()  # needs build_views() first
    return {
        "lead_rows_total": rows_total or 0,
        "lead_rows_rejected": rejected or 0,
        "rejections_by_reason": by_reason,
        "duplicate_lead_rows_merged": merged or 0,
        "field_warnings": warnings or 0,
        "events_total": lines,
        "malformed_events": malformed,
        "duplicate_events_dropped": duplicates,
        "orphan_events": orphans,
        "unknown_disposition_events": unknown,
    }
