"""
Pipeline tests: hand-made scenarios for the derived-fact rules, then whole-dataset properties
(idempotency, incremental == all-at-once, PII at rest, agreement with the reference model).
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from pathlib import Path

import pytest

from .conftest import SCHEMAS, read_reports, run
from .reference import reference_reports

HEADER = "customer_name,phone,policy_number\n"


def make_drop(root: Path, name: str, leads: dict[str, str] | None = None, events: list[dict] | None = None) -> Path:
    drop = root / name
    for batch, content in (leads or {}).items():
        p = drop / "leads" / "motor_renewal" / f"{batch}.csv"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    if events is not None:
        (drop / "events").mkdir(parents=True, exist_ok=True)
        lines = [e if isinstance(e, str) else json.dumps(e) for e in events]
        (drop / "events" / f"events_{name}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return drop


_ids = iter(range(1, 10_000))


def ev(etype, call, at, phone="9876543210", **payload):
    e = {"event_id": f"evt_{next(_ids):05d}", "event_type": etype, "workflow_id": "motor_renewal",
         "call_id": call, "occurred_at": at, "payload": payload}
    if phone is not None:
        e["phone"] = phone
    return e


def report(tmp_path: Path, db: Path) -> dict:
    out = tmp_path / "out"
    assert run(db, "report", "--out", str(out)) == 0
    files = read_reports(out)
    lead = list(csv.DictReader(io.StringIO(files["lead_report.csv"])))
    daily = list(csv.DictReader(io.StringIO(files["daily_overview.csv"])))
    return {"lead": lead, "daily": daily, "quality": json.loads(files["data_quality.json"]), "files": files}


# ---------------------------------------------------------------- derived facts
def test_override_wins_and_unknown_codes_are_ignored(tmp_path):
    drop = make_drop(tmp_path, "d1", {"batch_001": HEADER + "Asha,9876543210,MOT/1\n"}, [
        ev("call.initiated", "c1", "2026-10-01T10:00:00+05:30"),
        ev("call.connected", "c1", "2026-10-01T10:00:10+05:30"),
        ev("disposition.set", "c1", "2026-10-01T10:05:00+05:30", disposition_code="renewed"),
        # override has no phone; links through call_id. Earlier than a later set, still wins.
        ev("disposition.override", "c1", "2026-10-01T10:06:00+05:30", phone=None, disposition_code="not_interested"),
        ev("disposition.set", "c1", "2026-10-01T10:07:00+05:30", disposition_code="callback_requested"),
        ev("disposition.override", "c1", "2026-10-02T10:00:00+05:30", phone=None, disposition_code="RENEWD"),
    ])
    db = tmp_path / "x.db"
    run(db, "ingest", str(drop))
    r = report(tmp_path, db)
    lead = r["lead"][0]
    assert lead["current_disposition"] == "not_interested"  # unknown 'RENEWD' override ignored
    assert lead["bucket"] == "completed" and lead["ever_success"] == "false"
    assert r["quality"]["unknown_disposition_events"] == 1 and r["quality"]["orphan_events"] == 0


def test_buckets(tmp_path):
    leads = HEADER + "A,9000000001,R1\nB,9000000002,R2\nC,9000000003,R3\nD,9000000004,R4\n"
    events = [
        # R2: every call telephony-failed
        ev("call.initiated", "c2", "2026-10-01 10:00:00", phone="9000000002"),
        ev("call.telephony_failed", "c2", "2026-10-01 10:00:05", phone="9000000002", reason="sip_503"),
        # R3: one failed call, one unanswered -> dialed
        ev("call.initiated", "c3a", "2026-10-01 11:00:00", phone="9000000003"),
        ev("call.telephony_failed", "c3a", "2026-10-01 11:00:05", phone="9000000003"),
        ev("call.initiated", "c3b", "2026-10-02 11:00:00", phone="9000000003"),
        ev("call.ended", "c3b", "2026-10-02 11:00:30", phone="9000000003", duration_sec=0, end_reason="no_answer"),
        # R4: failed call + terminal disposition on another -> completed wins (rule order)
        ev("call.initiated", "c4a", "2026-10-01 12:00:00", phone="9000000004"),
        ev("call.telephony_failed", "c4a", "2026-10-01 12:00:05", phone="9000000004"),
        ev("call.initiated", "c4b", "2026-10-03 12:00:00", phone="9000000004"),
        ev("call.connected", "c4b", "2026-10-03 12:00:09", phone="9000000004"),
        ev("disposition.set", "c4b", "2026-10-03 12:05:00", phone="9000000004", disposition_code="renewed"),
    ]
    db = tmp_path / "x.db"
    run(db, "ingest", str(make_drop(tmp_path, "d1", {"batch_001": leads}, events)))
    buckets = {r["external_ref"]: r["bucket"] for r in report(tmp_path, db)["lead"]}
    assert buckets == {"R1": "yet_to_reach_out", "R2": "in_progress_telephony_failed",
                       "R3": "in_progress_dialed", "R4": "completed"}


def test_ist_dates_and_last_call_format(tmp_path):
    events = [
        ev("call.initiated", "c1", "2026-10-01T19:00:00Z"),         # = 2 Oct 00:30 IST
        ev("call.connected", "c1", "2026-10-01T19:00:10Z"),
        ev("disposition.set", "c1", "2026-10-01T19:10:00Z", disposition_code="renewed"),
        ev("call.initiated", "c0", "2026-10-01 23:59:59"),          # naive = IST, still 1 Oct
    ]
    db = tmp_path / "x.db"
    run(db, "ingest", str(make_drop(tmp_path, "d1", {"batch_001": HEADER + "A,9876543210,R1\n"}, events)))
    r = report(tmp_path, db)
    assert [(d["date"], d["total_calls"], d["connectivity_rate"], d["success_leads"]) for d in r["daily"]] == [
        ("2026-10-01", "1", "0.0000", "0"), ("2026-10-02", "1", "1.0000", "1")]
    assert r["lead"][0]["last_call_at"] == "2026-10-02T00:30:00+05:30"


def test_event_before_its_lead_counts_once_the_lead_arrives(tmp_path):
    db = tmp_path / "x.db"
    run(db, "ingest", str(make_drop(tmp_path, "d1", {}, [ev("call.initiated", "c1", "2026-10-01 10:00:00")])))
    assert report(tmp_path, db)["quality"]["orphan_events"] == 1
    run(db, "ingest", str(make_drop(tmp_path, "d2", {"batch_002": HEADER + "A,+91 98765 43210,R1\n"}, [])))
    r = report(tmp_path, db)
    assert r["quality"]["orphan_events"] == 0 and r["lead"][0]["total_calls"] == "1"


def test_duplicates_malformed_and_merge(tmp_path):
    e = ev("call.initiated", "c1", "2026-10-01 10:00:00")
    leads1 = HEADER + "A,9876543210,R1\n,,\nBad,12345,R2\n"
    leads2 = "Mobile No,Policy No,Insured Name,Language\n09876543210,R1,Asha Rao,TA\n"
    db = tmp_path / "x.db"
    run(db, "ingest", str(make_drop(tmp_path, "d1", {"batch_001": leads1}, [e, e, '{"event_id": "trunc', "{}", ""])))
    run(db, "ingest", str(make_drop(tmp_path, "d2", {"batch_002": leads2}, [e])))
    r = report(tmp_path, db)
    q = r["quality"]
    assert (q["lead_rows_total"], q["lead_rows_rejected"], q["duplicate_lead_rows_merged"]) == (3, 1, 1)
    assert q["rejections_by_reason"] == {"invalid_phone": 1}
    assert (q["events_total"], q["malformed_events"], q["duplicate_events_dropped"]) == (5, 2, 2)
    assert r["lead"][0]["batch_id"] == "batch_001"  # first row keeps the batch
    assert r["files"]["rejections.csv"] == "workflow_id,batch_id,row_number,reason\nmotor_renewal,batch_001,2,invalid_phone\n"


def test_broken_utf8_event_line_is_malformed_not_a_crash(tmp_path):
    drop = make_drop(tmp_path, "d1", {"batch_001": HEADER + "A,9876543210,R1\n"}, [])
    good = json.dumps(ev("call.initiated", "c1", "2026-10-01 10:00:00")).encode()
    broken = b'{"event_id": "\xff\xfe"}'
    (drop / "events" / "events_d1.jsonl").write_bytes(b"\r\n".join([broken, good, good]) + b"\r\n")
    db = tmp_path / "x.db"
    assert run(db, "ingest", str(drop)) == 0
    r = report(tmp_path, db)
    q = r["quality"]
    assert (q["events_total"], q["malformed_events"], q["duplicate_events_dropped"]) == (3, 1, 1)
    assert r["lead"][0]["total_calls"] == "1"


def test_non_utf8_lead_file_is_refused_and_leaves_nothing_behind(tmp_path):
    drop = make_drop(tmp_path, "d1", {"batch_001": HEADER})
    windows_1252 = HEADER.encode() + b"A,9876543210,R1\nJos\xe9,9876543211,R2\n"
    (drop / "leads" / "motor_renewal" / "batch_001.csv").write_bytes(windows_1252)
    db = tmp_path / "x.db"
    assert run(db, "ingest", str(drop)) == 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM ingested_files").fetchone()[0] == 0


# ---------------------------------------------------------------- whole-dataset properties
@pytest.mark.parametrize("seed", [1, 7, 42, 2026])
def test_matches_independent_reference_model(tmp_path, seed_data, seed):
    data = seed_data(seed)
    db = tmp_path / "x.db"
    run(db, "ingest", str(data / "drop_1"))
    run(db, "ingest", str(data / "drop_2"))
    run(db, "report", "--out", str(tmp_path / "out"))
    assert read_reports(tmp_path / "out") == reference_reports([data / "drop_1", data / "drop_2"], SCHEMAS)


def test_incremental_equals_all_at_once_and_reruns_change_nothing(tmp_path, seed_data):
    data = seed_data(7)
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    run(a, "ingest", str(data / "drop_1"))
    run(a, "report", "--out", str(tmp_path / "mid"))  # a report in between must not change anything
    run(a, "ingest", str(data / "drop_2"))
    run(a, "ingest", str(data / "drop_1"))             # re-runs are no-ops
    run(a, "ingest", str(data))                       # re-runs are no-ops
    run(b, "ingest", str(data))                       # both drops in one go
    run(a, "report", "--out", str(tmp_path / "ra"))
    run(b, "report", "--out", str(tmp_path / "rb"))
    assert read_reports(tmp_path / "ra") == read_reports(tmp_path / "rb")


def test_changed_file_is_refused(tmp_path, seed_data):
    data = seed_data(1)
    db = tmp_path / "x.db"
    run(db, "ingest", str(data / "drop_1"))
    other = tmp_path / "copy"
    make_drop(other, "drop_1", {"batch_001": HEADER + "A,9876543210,R1\n"})
    assert run(db, "ingest", str(other / "drop_1")) == 1


def test_no_plaintext_pii_at_rest_and_ledger_is_append_only(tmp_path, seed_data):
    data = seed_data(42)
    db = tmp_path / "x.db"
    run(db, "ingest", str(data))
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    blob = db.read_bytes()
    sample = list(csv.DictReader(open(data / "drop_1/leads/motor_renewal/batch_001.csv", encoding="utf-8")))[:50]
    for r in sample:
        digits = "".join(ch for ch in r["phone"] if ch.isdigit())[-10:]
        if r["customer_name"].strip():
            assert r["customer_name"].encode() not in blob
        if len(digits) == 10:
            assert digits.encode() not in blob
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE events SET event_type = 'x'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM events")
