#!/usr/bin/env python3
"""Entry point: python solution/pipeline.py <ingest|report|reset> ...  (see au_ledger/cli.py)"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from au_ledger.cli import main  # noqa: E402

if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # output piped into `head` etc.
        sys.stderr.close()
        sys.exit(0)
