# Submission

> 📒 **Visual tour** (architecture, design decisions and examples): [`solution/README.md`](solution/README.md)

## Candidate
- **Name:** Satender Sanwal
- **Assignment chosen:** A (Data): Interaction Ledger & Reporting Pipeline
- **Time spent (honest estimate):** a few hours. AI agents wrote the code, tests and docs from the brief
  (details in [`AI_USAGE.md`](AI_USAGE.md)), so this isn't comparable to 6–8 hours of hand-coding.

## How to run
```bash
# from a clean clone, Python 3.11+
python -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r solution/requirements.txt          # repo requirements + cryptography

python assignment-a-data/tools/generate_data.py --seed 42 --scale small --out data
python solution/pipeline.py ingest data/drop_1
python solution/pipeline.py ingest data/drop_2      # or: ingest data  (all drops, in name order)
python solution/pipeline.py report --out reports/

pytest                                               # 67 tests, ~10 s

python solution/pipeline.py reset                    # wipe the DB before ingesting a different seed
```
Details and options: [`solution/README.md`](solution/README.md).

## Design

```mermaid
flowchart LR
    CSV["leads/*.csv"] --> L["validate + normalise<br/>(schema order)"]
    L -->|rejected| LR[("lead_rows<br/>append-only audit")]
    L -->|valid| M["merge by<br/>(workflow, phone_hash)"] --> LEADS[("leads<br/>PII encrypted")]
    M --> LR
    JSONL["events/*.jsonl"] --> E["parse, dedupe by event_id"] --> EV[("events<br/>append-only ledger")]
    LEADS --> J{{"report time:<br/>JOIN events ↔ leads"}}
    EV --> J
    J --> R["5 report files<br/>(SQL aggregation)"]
```

**Database (SQLite, schema in [`solution/au_ledger/db.py`](solution/au_ledger/db.py))**

| Table | Purpose | Key constraints |
|---|---|---|
| `ingested_files` | One row per input file, with its SHA-256 and per-file event counters (lines, malformed, duplicates). | PK `file_key` (`leads/<wf>/<file>` or `events/<file>`) |
| `leads` | Current state of each lead. Identity is `(workflow_id, phone_hash)`. Non-PII fields as JSON in `attributes`; PII fields (`customer_name`, `phone`) as one encrypted blob in `pii`. `batch_id` is set once, by the first valid row. | UNIQUE `(workflow_id, phone_hash)` |
| `lead_rows` | Append-only audit of every non-blank lead row: `created` / `merged` / `rejected` + reason + warning count. No PII. Source of `rejections.csv` and the lead-row counters. | PK `(workflow_id, batch_id, row_number)` |
| `events` | **The interaction ledger.** One row per unique `event_id`; time stored as UTC epoch; phone stored only as its blind index. | PK `event_id`; triggers block UPDATE/DELETE |
| `dispositions` | The catalogue from `dispositions.csv`, reloaded on every run. | PK `(workflow_id, code)` |

**Linking happens at report time, not at ingest.** Events are never stamped with a `lead_id`.
Every report JOINs `events` to `leads` on `(workflow_id, phone_hash)`, and overrides link through
their `call_id` to the lead of that call's other linked events. As a result:
- an event that arrived before its lead (an orphan after drop 1) counts as soon as the lead is ingested, and orphan
  counts always reflect the final state;
- the ledger is truly append-only (enforced by triggers): there's no back-filling or re-linking.

**PII at rest.** `customer_name` and `phone` are encrypted with Fernet (AES-128-CBC + HMAC).
To match events to leads *without decrypting*, the canonical phone is also stored as a **blind index**:
HMAC-SHA256 under a secret key derived from the master key. A plain SHA-256 of a 10-digit
mobile number could be brute-forced in seconds; the keyed HMAC can't be reversed without the key. Event
phones are stored only as that hash. Reports decrypt a phone only to produce the `+91******1234` mask.
The key comes from `LEDGER_KEY`, or a git-ignored key file (chmod 600) created on first run.

**Idempotent and incremental.** At the file level, a file whose key and SHA-256 were already ingested is skipped,
so re-running a drop changes nothing, not even the counters. At the record level, primary keys on `event_id` and
`(workflow_id, batch_id, row_number)` make double inserts impossible anyway. Each file is processed in **one
transaction together with its `ingested_files` row**, so a crash mid-file leaves no partial state and the next
run redoes the file. Drop 2 never re-processes drop 1's files (stretch goal: truly incremental ingest).
Reports are recomputed from the database each time, which takes about 9 s at the large scale; see the trade-off below.

**Reports in SQL (stretch goal).** [`report.py`](solution/au_ledger/report.py) builds a chain of temp tables:
`linked → call_lead → ev → effective → facts → lead_stats / lead_current → lead_view`. The five
report files are simple `SELECT … ORDER BY` statements over these tables. The only application-side steps
are decrypting phones for masking, and formatting `connectivity_rate` to 4 decimals.

## Decisions & assumptions

| Decision | Why | Alternative considered |
|---|---|---|
| SQLite | Zero setup, a single file, a real SQL engine with window functions; fast enough for the large scale | Postgres via the provided compose file: better concurrency, but more setup for reviewers |
| Link events to leads at report time (JOIN), never store `lead_id` on events | Late-arriving leads, and the "same result incrementally or all at once" rule, come for free; the ledger stays immutable | Back-fill `lead_id` when a lead arrives: needs UPDATEs to the ledger and re-link bookkeeping |
| Ingest order: drops in the order given; within a drop, workflows and files in name order, leads before events | The spec defines the order for leads; events don't depend on order because linking is lazy | — |
| A re-ingested file name with **different** content is refused with an error | Silently treating it as new would double-count rows; silently skipping it would hide a corrected file | Treat it as a new batch version |
| Two columns mapping to the same field: the **left-most** wins | Deterministic; doesn't happen in the data | Last wins / reject the file |
| A required *non-phone* field present but invalid → `invalid:<field>` | Can't happen with the given schemas (required fields are `string` / `phone`), but the code shouldn't crash for future schemas | Treat it as `missing_required` |
| Decimal rounding is **ROUND_HALF_UP** (`0.005 → 0.01`) | "Round to 2 places" in business terms; Python's default banker's rounding surprises people | Half-even |
| Decimals: only `₹ / Rs / Rs. / INR` prefixes; commas are removed wherever they appear; negatives, `-`, words and exponents are invalid | Follows the spec literally; strict comma grouping would also reject valid Indian lakh format (`1,23,456`) | Validate comma positions |
| Dates allow 1- or 2-digit day and month (`5/9/2026`), but only 4-digit years | Common in uploads, and unambiguous because dates are day-first | Strict 2-digit |
| Defaults are applied on every write rather than only "after merging" | Equivalent: a default is only ever replaced by a later non-null value, which is exactly what merging does | — |
| An event without a usable `occurred_at` counts as **malformed** | It can't be placed on a date; the spec only names invalid JSON and missing `event_id`. Never happens in the generated data | Treat it as an orphan |
| Duplicate `event_id`: the **first** occurrence is kept, even if the content differs | The spec says to skip later duplicates; first-seen is deterministic across incremental and all-at-once runs | Last wins |
| Effective-disposition ties (same `occurred_at`): the later-ingested event wins | Deterministic | Lexical `event_id` order |
| A call's date and lead come from its earliest linked `call.initiated` | The spec defines a call by its initiated event | — |
| `rejections_by_reason` lists only reasons that occurred, sorted by key | The example in the spec looks illustrative; listing zero-count reasons would require guessing every reason | Always list `invalid_phone` and every `missing_required:*` |
| `connectivity_rate` uses Python's `f"{x:.4f}"` | Matches the spec's example (`0.5625`) | Decimal half-up |
| PII = fields flagged `"pii": true`, plus phones in events (stored only as hashes) | An event phone identifies a person just as much | Store event phones encrypted as well: unnecessary, since reports never need them |
| A lead file that isn't valid UTF-8 is refused; a broken event **line** is counted as malformed | Guessing an encoding could silently corrupt names; one bad line shouldn't block a whole event file | Decode with replacement characters |
| SQLite tuned for bulk loading: 256 MB cache, fewer WAL checkpoints, `synchronous = NORMAL` | Halves the large-scale run on a laptop. The cost (a power cut can lose the last file) is covered by idempotent re-ingest | Default settings: 164 s on the same laptop |
| This repository is public | The brief asks for a private repo with reviewer access, but the application form asks for a publicly accessible link, and the reviewer handles in the brief are unfilled placeholders | A private repo; happy to switch and add reviewers |

Sanity check: with `--seed 42`, the outputs reproduce the two example values printed in the
assignment spec (`connectivity_rate` `0.5625` for `motor_renewal` on 2026-10-01, and
`last_call_at` `2026-10-14T17:55:24+05:30` for the first lead).

## Failure modes considered

**Handled**
- **Re-running a drop, or running the same drops in a different grouping** (`drop_1`, `drop_2` vs `data/`): identical reports (tested).
- **Crash or kill mid-ingest:** one transaction per file, so the file is either fully applied or not at all, and the next run picks it up.
- **A changed file under an already-ingested name:** refused with a clear message (`reset` or a new `--db`).
- **Dirty leads:** six phone formats, BOM, extra or renamed or re-ordered columns, missing columns, short rows, blank rows,
  impossible dates, currency prefixes, enum case and spacing.
- **Dirty events:** truncated JSON, non-object JSON, missing `event_id`, duplicate ids within a file and across drops,
  missing or invalid phones, unknown workflows (orphans), overrides without a phone, unknown codes, three timestamp formats.
- **Broken encoding:** an event line with invalid UTF-8 is counted as malformed; a lead file that isn't UTF-8 is
  refused with a clear message and nothing from it is stored (tested).
- **Events before their lead:** counted once the lead arrives (tested).
- **Attempts to edit the ledger:** blocked by SQLite triggers (tested).
- **PII:** no names or phone numbers in plaintext in the database file (tested by scanning the raw file bytes).

**Not handled / known limits**
- **Losing the key** makes PII unreadable and breaks phone matching for new events. Key rotation isn't implemented
  (it would need re-encryption and re-indexing).
- **A batch file renamed but otherwise identical** is treated as a new batch (its rows become merged duplicates).
- **Concurrent `ingest` processes** on one DB are serialised by SQLite's write lock (`BEGIN IMMEDIATE`), but haven't been stress-tested.
- **Reports are recomputed in full** on each `report` (~9 s at the large scale). That's fine at this size; see the production note below.
- **A lead row whose phone changes** can't happen: phone is the identity, so it would be a different lead.

## Testing
`pytest` from the repo root runs 67 tests in about 10 s:
- **Rules (`test_rules.py`):** header normalisation; every generator phone format plus invalid ones; all date formats including
  impossible dates; currency prefixes, commas, negatives and rounding; enums; IST handling of naive timestamps;
  rejection order (first failure in schema order); optional-field warnings; alias headers.
- **Derived facts (`test_pipeline.py`, hand-built drops):** an override beats a later set; unknown codes are ignored and
  fall back; all four buckets, including terminal outranking telephony-failed; IST date boundaries (19:00Z = next day IST);
  the `last_call_at` format; an orphan event that resolves when its lead arrives in a later drop; malformed and duplicate
  counters; merges keeping the first `batch_id`; broken UTF-8 in event and lead files.
- **Whole-dataset properties:** incremental equals all at once, and re-runs are no-ops; a changed file is refused;
  no plaintext PII in the DB file; the ledger is append-only.
- **Differential test:** [`tests/reference.py`](solution/tests/reference.py) is an independent, naive
  pure-Python model of the spec (dicts, no DB, no SQL). On seeds 1, 7, 42 and 2026, the pipeline's five files are
  **byte-identical** to the model's. A one-off script run also matched on ten more seeds (0, 3, 11, 99, 123, 555,
  1000, 4242, 31337, 99999) and on the large seed-42 dataset. The model reuses the value normalisers and row
  validation, so it cross-checks linking and aggregation; those shared rules rely on the unit tests.
- **Not tested:** Postgres; concurrent writers; behaviour after key loss.

## Results

**Small, seed 42** (`data_quality.json`):
```json
{"lead_rows_total": 2057, "lead_rows_rejected": 108,
 "rejections_by_reason": {"invalid_phone": 42, "missing_required:customer_name": 25,
   "missing_required:order_id": 13, "missing_required:phone": 14, "missing_required:policy_number": 14},
 "duplicate_lead_rows_merged": 57, "field_warnings": 122, "events_total": 8745, "malformed_events": 8,
 "duplicate_events_dropped": 237, "orphan_events": 462, "unknown_disposition_events": 18}
```

**Large, seed 42** (143,990 lead rows, 632,602 event lines), on a Windows 11 laptop, Python 3.12:

| Step | Time |
|---|---|
| `ingest drop_1` | ~27 s |
| `ingest drop_2` | ~47 s |
| `report` | ~9 s |
| **Total** | **~85 s** (target < 2 min) |

With SQLite's default settings the same laptop took 164 s, missing the target: most of the time went into random
index inserts through a 2 MB page cache. A bigger cache and fewer WAL checkpoints roughly halved it.

The DB is about 300 MB. A first version of the report step took over 2 minutes at this scale: SQLite was
re-evaluating per-lead aggregate CTEs for every lead (quadratic). Materialising them into temp tables
with primary keys fixed it (from minutes to 0.3 s for that step).

**Surprising things in the data**
- Most orphans are calls to leads that were *rejected*, not numbers that were never uploaded. At the large
  scale, of ~34k non-override orphan events: 15.5k belong to rows rejected for a missing name or reference,
  12.2k carry an invalid phone, and only 6.3k are numbers that never appeared in any upload. Rejecting a row silently hides its calls from every report, which is
  worth showing to clients as its own metric.
- Overrides often land in **drop 2** for calls from drop 1, and some duplicate events cross drops, so both
  dedupe and linking must work across drops.
- `batch_003` renames and re-orders every column and adds an `agent_notes` column: header aliasing is essential.
- About 1% of disposition codes are typos (`RENEWD`, `call_back`). Those calls fall back to their previous valid
  disposition, or have none.

## Production note: 100k leads/day
- **Postgres** instead of SQLite, with `events` partitioned by month, and the same PK/unique constraints for idempotency.
  Load files with `COPY` into staging tables, then `INSERT … ON CONFLICT DO NOTHING`.
- **Scheduling:** an object-storage notification (or cron) per drop, triggering an orchestrated job (Airflow/Temporal)
  with one task per file. File-level idempotency means retries are always safe.
- **Incremental reporting:** maintain per-call and per-lead fact tables updated only for leads touched by the new
  drop (late leads re-link their own events), instead of recomputing everything.
- **Backfills:** reports are pure functions of `events + leads + catalogue`, so a backfill is just a re-run of
  `report` for a date range. A corrected file becomes a new versioned file, never an in-place edit.
- **Keys** in a KMS with envelope encryption, and a versioned blind-index key, so rotation is possible.
- **Monitoring:** alert on orphan rate, rejection rate and malformed lines per drop, which are early signals of upstream breakage.

## If I had another day
1. Make reports incremental (only recompute leads and calls touched by a drop), and add `report --as-of <drop>`.
2. Key rotation for the encryption key and blind-index key, with a re-index command.
3. Postgres backend behind the same SQL (CI running against both).
4. A property-based test (Hypothesis) generating random messy rows for the normalisers.
5. A `rejected_lead_calls` metric in `data_quality.json`, so hidden calls on rejected leads are visible.
