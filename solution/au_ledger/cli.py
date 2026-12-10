"""
Command-line interface.

    python solution/pipeline.py ingest data/drop_1            # one drop
    python solution/pipeline.py ingest data/drop_1 data/drop_2
    python solution/pipeline.py ingest data                   # every drop in data/, in name order
    python solution/pipeline.py report --out reports/
    python solution/pipeline.py reset                         # delete the database (start over)

Options (before the command): --db PATH (default solution/var/ledger.db),
--schemas DIR (default assignment-a-data/schemas), --key-file PATH (or env LEDGER_KEY).
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import db
from .ingest import IngestError, ingest_path
from .pii import PiiVault
from .report import write_reports
from .schema import load_dispositions, load_schemas

SOLUTION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SOLUTION_DIR.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pipeline.py", description="Interaction ledger & reporting pipeline")
    parser.add_argument("--db", type=Path, default=SOLUTION_DIR / "var" / "ledger.db")
    parser.add_argument("--schemas", type=Path, default=REPO_ROOT / "assignment-a-data" / "schemas")
    parser.add_argument("--key-file", type=Path, default=None, help="default: <db>.key")
    sub = parser.add_subparsers(dest="command", required=True)
    p_ingest = sub.add_parser("ingest", help="ingest one or more drops")
    p_ingest.add_argument("paths", nargs="+", type=Path)
    p_report = sub.add_parser("report", help="write the five report files")
    p_report.add_argument("--out", type=Path, default=Path("reports"))
    sub.add_parser("reset", help="delete the database and its key")
    args = parser.parse_args(argv)

    key_file = args.key_file or args.db.with_name(args.db.name + ".key")
    if args.command == "reset":
        for p in (args.db, args.db.with_name(args.db.name + "-wal"), args.db.with_name(args.db.name + "-shm"), key_file):
            p.unlink(missing_ok=True)
        print(f"removed {args.db} and its key")
        return 0

    schemas = load_schemas(args.schemas)
    vault = PiiVault.load(key_file)
    conn = db.connect(args.db)
    db.load_dispositions(conn, load_dispositions(args.schemas))
    started = time.perf_counter()
    try:
        if args.command == "ingest":
            for path in args.paths:
                if not path.exists():
                    print(f"error: {path} does not exist", file=sys.stderr)
                    return 2
                summary = ingest_path(conn, path, schemas, vault)
                print(f"{path}: ingested {len(summary.files_ingested)} file(s), "
                      f"skipped {len(summary.files_skipped)} already-ingested file(s)")
        else:
            written = write_reports(conn, args.out, schemas, vault)
            for name, rows in written.items():
                print(f"  {args.out / name}" + (f"  ({rows} rows)" if name.endswith(".csv") else ""))
    except IngestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"done in {time.perf_counter() - started:.2f}s")
    return 0
