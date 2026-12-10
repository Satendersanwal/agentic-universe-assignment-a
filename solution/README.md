<div align="center">

# 📒 Interaction Ledger & Reporting Pipeline

**Messy lead uploads + out-of-order call events → an append-only ledger → five exact client reports.**

Agentic Universe take-home · Assignment A (Data)

![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-67%20passing-2ea44f)
![PII](https://img.shields.io/badge/PII-encrypted%20at%20rest-6f42c1)
![Reports](https://img.shields.io/badge/reports-aggregated%20in%20SQL-orange)
![Large scale](https://img.shields.io/badge/large%20dataset-85%20s-blue)

</div>

| 🧾 **2,057** lead rows → **1,892** leads | 📞 **8,745** event lines → ledger | ✅ **byte-identical** to an independent model on 4 seeds | ⚡ **633k events in ~85 s** on a laptop |
|:---:|:---:|:---:|:---:|

> Design decisions, assumptions and failure modes are in [`../SUBMISSION.md`](../SUBMISSION.md).

---

## ⚡ Quick start (from the repository root)

```bash
python -m venv .venv && source .venv/bin/activate      # Python 3.11+ (Windows: .venv/Scripts/activate)
pip install -r solution/requirements.txt

python assignment-a-data/tools/generate_data.py --seed 42 --scale small --out data
python solution/pipeline.py ingest data/drop_1
python solution/pipeline.py ingest data/drop_2
python solution/pipeline.py report --out reports/

pytest                                                   # 67 tests, ~10 s
```

| Command | What it does |
|---|---|
| `ingest <drop> [<drop> …]` | Ingest one or more drops, or a folder of drops (`ingest data` = all drops in name order). Re-running is a no-op. |
| `report --out <dir>` | Write `batch_summary.csv`, `daily_overview.csv`, `lead_report.csv`, `rejections.csv`, `data_quality.json`. |
| `reset` | Delete the database and its key (do this before ingesting a different seed). |
| Options (before the command) | `--db PATH` (default `solution/var/ledger.db`) · `--schemas DIR` · `--key-file PATH` or env `LEDGER_KEY` |

---

## 🧠 How it works

```mermaid
flowchart LR
    subgraph IN["📥 Inputs (per drop)"]
        CSV["leads/&lt;workflow&gt;/batch_*.csv<br/>6 phone formats · renamed columns<br/>blank rows · ₹ / Rs / INR"]
        JSONL["events/*.jsonl<br/>duplicates · truncated lines<br/>3 timestamp formats"]
    end
    subgraph ING["🔧 ingest (one transaction per file)"]
        V["validate in schema order<br/>first failure = reason"]
        MG["merge on (workflow, phone)<br/>first row keeps batch_id"]
        P["parse → dedupe by event_id"]
    end
    subgraph DB["🗄️ SQLite"]
        LEADS[("leads<br/>🔒 PII encrypted")]
        LR[("lead_rows<br/>append-only audit")]
        EV[("events<br/>append-only ledger")]
    end
    subgraph REP["📊 report (pure SQL)"]
        J{{"JOIN events ↔ leads<br/>on HMAC(phone)"}}
        OUT["5 report files"]
    end
    CSV --> V -->|rejected| LR
    V -->|valid| MG --> LEADS
    MG --> LR
    JSONL --> P --> EV
    LEADS --> J
    EV --> J --> OUT
```

**The key idea: events are linked to leads at report time, never at ingest.**
The ledger never stores a `lead_id`. Every report joins `events` to `leads` on `(workflow_id, phone_hash)`.
An event that arrived *before* its lead (an orphan after drop 1) starts counting as soon as the lead
arrives in drop 2, without editing a single ledger row. Database triggers reject any `UPDATE` or `DELETE` on the ledger.

### Data model

```mermaid
erDiagram
    leads ||--o{ lead_rows : "created / merged by"
    leads ||..o{ events : "linked at report time via phone_hash"
    dispositions ||..o{ events : "validates disposition_code"
    ingested_files ||--o{ events : "source_file"

    leads {
        int lead_id PK
        text workflow_id "UNIQUE with phone_hash"
        text phone_hash "HMAC-SHA256 blind index"
        text batch_id "set once, by the first row"
        text external_ref
        json attributes "non-PII fields"
        blob pii "Fernet-encrypted name + phone"
    }
    lead_rows {
        text workflow_id PK
        text batch_id PK
        int row_number PK
        text outcome "created | merged | rejected"
        text reason
        int warnings
    }
    events {
        text event_id PK "dedupe key"
        text event_type
        text call_id
        real occurred_epoch "UTC"
        text phone_hash "no raw phone stored"
        text disposition_code
    }
    ingested_files {
        text file_key PK
        text sha256 "re-run = no-op"
        int lines_total
        int malformed
        int duplicates
    }
    dispositions {
        text workflow_id PK
        text code PK
        bool is_terminal
        bool is_success
    }
```

### Lead bucket: first matching rule wins

```mermaid
flowchart LR
    A([lead]) --> B{any counted<br/>calls?}
    B -- no --> Y["yet_to_reach_out"]
    B -- yes --> C{any call's effective<br/>disposition terminal?}
    C -- yes --> D["completed"]
    C -- no --> E{every call<br/>telephony_failed?}
    E -- yes --> F["in_progress_telephony_failed"]
    E -- no --> G["in_progress_dialed"]
```

Effective disposition of a call = **latest valid override**, else **latest valid set**. Codes not in
`dispositions.csv` are ignored, so a typo like `RENEWD` falls back to the previous valid disposition.

---

## 🔒 PII never touches the disk in plaintext

Names and phones are encrypted with **Fernet** (AES + HMAC). To match events to leads *without decrypting*,
each phone is also stored as a **blind index**: HMAC-SHA256 under a secret key. Equal phones give equal hashes,
so SQL can join on them, but nobody without the key can reverse them. (A plain SHA-256 of a 10-digit
mobile number could be brute-forced in seconds.)

A test scans the raw database file and asserts that no name or phone number appears in it.

---

## 📊 What the reports show (seed 42)

<details>
<summary><b>Sample of <code>lead_report.csv</code></b></summary>

```csv
workflow_id,external_ref,batch_id,phone_masked,bucket,total_calls,connected_calls,last_call_at,current_disposition,ever_success
motor_renewal,MOT/2026/100000,batch_003,+91******1819,completed,4,1,2026-10-14T17:55:24+05:30,not_interested,false
motor_renewal,MOT/2026/100001,batch_001,+91******7940,completed,4,4,2026-10-06T07:25:18+05:30,not_interested,false
motor_renewal,MOT/2026/100002,batch_001,+91******5940,completed,1,1,2026-10-04T17:10:45+05:30,renewed,true
motor_renewal,MOT/2026/100003,batch_001,+91******0341,yet_to_reach_out,0,0,,,false
```
`2026-10-14T17:55:24+05:30` and the `0.5625` connectivity rate on 2026-10-01 are the example values printed in the
assignment spec; seed 42 reproduces both.
</details>

---

## ✅ Tested three ways

1. **Rule tests:** every phone format the generator produces, impossible dates, currency prefixes, rejection order, warnings.
2. **Scenario tests:** hand-built drops for overrides, buckets, IST day boundaries, and an event that arrives before its lead.
3. **Differential test:** [`tests/reference.py`](tests/reference.py) is an independent, naive pure-Python model of the spec
   (dicts, no DB, no SQL). On seeds 1, 7, 42 and 2026 the pipeline's five files are **byte-identical** to it.

Plus properties: re-runs change nothing; `drop_1` then `drop_2` equals both at once; a changed file is refused;
the ledger rejects `UPDATE` / `DELETE`.

---

## 🚀 Performance (stretch goal)

Reports are built from a chain of indexed temp tables
(`linked → call_lead → ev → effective → facts → lead_stats → lead_view`).
A first version that used plain CTEs was quadratic at 140k leads; materialising each step fixed it.

---

## 🗂️ Layout

```
solution/
├── pipeline.py              entry point
├── au_ledger/
│   ├── cli.py               ingest / report / reset
│   ├── normalize.py         headers · phone · date · decimal · enum · timestamps (pure functions)
│   ├── schema.py            workflow schemas, catalogue, row validation + rejection order
│   ├── pii.py               Fernet encryption + HMAC blind index
│   ├── db.py                SQLite schema, append-only triggers, transactions
│   ├── ingest.py            leads + events, file-level and record-level idempotency
│   └── report.py            the five reports, aggregated in SQL
└── tests/
    ├── test_rules.py        value rules
    ├── test_pipeline.py     scenarios + whole-dataset properties
    └── reference.py         independent model for differential testing
```
