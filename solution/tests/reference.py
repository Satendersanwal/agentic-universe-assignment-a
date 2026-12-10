"""
An independent, deliberately naive re-implementation of the report rules: plain Python dicts,
no database, no SQL, no encryption. It reads the raw drop folders directly.

It exists only for differential testing: the real pipeline (SQLite + SQL aggregation) and this
model are written differently, so if both produce byte-identical reports on several random
seeds, a logic bug would have to be made the same way twice. Value normalisation (phones,
dates, ...) is shared on purpose; those rules have their own unit tests.
"""

from __future__ import annotations

import csv
import io
import json
from collections import defaultdict
from pathlib import Path

from au_ledger.normalize import IST, normalize_phone, parse_timestamp
from au_ledger.schema import load_dispositions, load_schemas, validate_row


def reference_reports(drops: list[Path], schema_dir: Path) -> dict[str, str]:
    schemas = load_schemas(schema_dir)
    catalogue = {(d["workflow_id"], d["code"]): d for d in load_dispositions(schema_dir)}

    leads: dict[tuple[str, str], dict] = {}  # (workflow, phone) -> lead
    rejections, quality = [], defaultdict(int)
    by_reason: dict[str, int] = defaultdict(int)
    events: dict[str, dict] = {}  # event_id -> first occurrence
    order: list[str] = []

    for drop in drops:
        for wf_dir in sorted((drop / "leads").iterdir()):
            schema = schemas[wf_dir.name]
            for path in sorted(wf_dir.glob("*.csv")):
                rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
                columns = schema.map_headers(rows[0])
                n = 0
                for cells in rows[1:]:
                    if all(not c.strip() for c in cells):
                        continue
                    n += 1
                    quality["lead_rows_total"] += 1
                    result = validate_row(schema, {f: cells[i] if i < len(cells) else "" for i, f in columns.items()})
                    if result.reason:
                        quality["lead_rows_rejected"] += 1
                        by_reason[result.reason] += 1
                        rejections.append((wf_dir.name, path.stem, n, result.reason))
                        continue
                    quality["field_warnings"] += result.warnings
                    key = (wf_dir.name, result.values[schema.phone_field])
                    if key in leads:
                        quality["duplicate_lead_rows_merged"] += 1
                        leads[key]["values"].update({k: v for k, v in result.values.items() if v is not None})
                    else:
                        leads[key] = {"workflow": wf_dir.name, "batch": path.stem, "values": dict(result.values)}
        for path in sorted((drop / "events").glob("*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                quality["events_total"] += 1
                try:
                    e = json.loads(line)
                except ValueError:
                    e = None
                if not isinstance(e, dict) or not e.get("event_id") or parse_timestamp(e.get("occurred_at")) is None:
                    quality["malformed_events"] += 1
                    continue
                if e["event_id"] in events:
                    quality["duplicate_events_dropped"] += 1
                    continue
                e["_t"] = parse_timestamp(e["occurred_at"])
                e["_seq"] = len(order)
                events[e["event_id"]] = e
                order.append(e["event_id"])

    # ---- link events to leads (after everything is loaded = "final state")
    def lead_of(e):
        phone = normalize_phone(e["phone"]) if isinstance(e.get("phone"), str) else None
        return (e.get("workflow_id"), phone) if (e.get("workflow_id"), phone) in leads else None

    call_owner: dict[str, tuple] = {}
    for eid in order:
        e = events[eid]
        if e["event_type"] != "disposition.override" and e.get("call_id") and lead_of(e):
            call_owner.setdefault(e["call_id"], lead_of(e))
    linked = []
    for eid in order:
        e = events[eid]
        owner = call_owner.get(e.get("call_id")) if e["event_type"] == "disposition.override" else lead_of(e)
        if owner is None:
            quality["orphan_events"] += 1
        else:
            linked.append((e, owner))

    calls: dict[str, dict] = {}
    for e, owner in linked:
        c = calls.setdefault(e["call_id"], {"init": None, "lead": None, "connected": False, "failed": False,
                                           "sets": [], "overrides": []})
        t = e["event_type"]
        if t == "call.initiated" and (c["init"] is None or e["_t"] < c["init"]):
            c["init"], c["lead"] = e["_t"], owner
        elif t == "call.connected":
            c["connected"] = True
        elif t == "call.telephony_failed":
            c["failed"] = True
        elif t in ("disposition.set", "disposition.override"):
            code = e["payload"].get("disposition_code")
            if (owner[0], code) not in catalogue:
                quality["unknown_disposition_events"] += 1
                continue
            c["overrides" if t == "disposition.override" else "sets"].append((e["_t"], e["_seq"], code))
    calls = {cid: c for cid, c in calls.items() if c["init"] is not None}
    for c in calls.values():
        pool = c["overrides"] or c["sets"]
        c["eff"] = max(pool)[2] if pool else None
        info = catalogue.get((c["lead"][0], c["eff"]), {})
        c["terminal"], c["success"] = info.get("is_terminal", False), info.get("is_success", False)

    per_lead = defaultdict(list)
    for c in calls.values():
        per_lead[c["lead"]].append(c)

    def bucket(cs):
        if not cs:
            return "yet_to_reach_out"
        if any(c["terminal"] for c in cs):
            return "completed"
        if all(c["failed"] for c in cs):
            return "in_progress_telephony_failed"
        return "in_progress_dialed"

    out: dict[str, str] = {}
    # batch_summary
    counts = defaultdict(lambda: defaultdict(int))
    for key, lead in leads.items():
        b = counts[(lead["workflow"], lead["batch"])]
        b["total"] += 1
        b[bucket(per_lead[key])] += 1
    lines = ["workflow_id,batch_id,total_leads,yet_to_reach_out,in_progress_telephony_failed,in_progress_dialed,completed"]
    for (wf, batch), b in sorted(counts.items()):
        lines.append(f"{wf},{batch},{b['total']},{b['yet_to_reach_out']},{b['in_progress_telephony_failed']},"
                     f"{b['in_progress_dialed']},{b['completed']}")
    out["batch_summary.csv"] = "\n".join(lines) + "\n"
    # daily_overview
    days = defaultdict(lambda: {"total": 0, "connected": 0, "success": set()})
    for c in calls.values():
        d = days[(c["lead"][0], c["init"].astimezone(IST).date().isoformat())]
        d["total"] += 1
        d["connected"] += c["connected"]
        if c["success"]:
            d["success"].add(c["lead"])
    lines = ["workflow_id,date,total_calls,connected_calls,connectivity_rate,success_leads"]
    for (wf, day), d in sorted(days.items()):
        lines.append(f"{wf},{day},{d['total']},{d['connected']},{d['connected'] / d['total']:.4f},{len(d['success'])}")
    out["daily_overview.csv"] = "\n".join(lines) + "\n"
    # lead_report
    rows = []
    for key, lead in leads.items():
        cs = sorted(per_lead[key], key=lambda c: c["init"])
        ref = lead["values"][schemas[lead["workflow"]].reference_field]
        last = cs[-1]["init"].astimezone(IST).replace(microsecond=0).isoformat() if cs else ""
        with_disp = [c for c in cs if c["eff"]]
        rows.append([lead["workflow"], ref, lead["batch"], "+91******" + key[1][-4:], bucket(cs), str(len(cs)),
                     str(sum(c["connected"] for c in cs)), last, with_disp[-1]["eff"] if with_disp else "",
                     "true" if any(c["success"] for c in cs) else "false"])
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["workflow_id", "external_ref", "batch_id", "phone_masked", "bucket", "total_calls",
                "connected_calls", "last_call_at", "current_disposition", "ever_success"])
    w.writerows(sorted(rows, key=lambda r: (r[0], r[1])))
    out["lead_report.csv"] = buf.getvalue()
    # rejections
    lines = ["workflow_id,batch_id,row_number,reason"] + [f"{a},{b},{n},{r}" for a, b, n, r in sorted(rejections)]
    out["rejections.csv"] = "\n".join(lines) + "\n"
    # data quality
    keys = ["lead_rows_total", "lead_rows_rejected", "rejections_by_reason", "duplicate_lead_rows_merged",
            "field_warnings", "events_total", "malformed_events", "duplicate_events_dropped", "orphan_events",
            "unknown_disposition_events"]
    q = {k: (dict(sorted(by_reason.items())) if k == "rejections_by_reason" else quality[k]) for k in keys}
    out["data_quality.json"] = json.dumps(q, indent=2) + "\n"
    return out

