"""Shared fixtures: paths, a fixed test key, and helpers to generate data and run the pipeline."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

SOLUTION = Path(__file__).resolve().parents[1]
REPO = SOLUTION.parent
SCHEMAS = REPO / "assignment-a-data" / "schemas"
GENERATOR = REPO / "assignment-a-data" / "tools" / "generate_data.py"
sys.path.insert(0, str(SOLUTION))

from au_ledger.cli import main  # noqa: E402


@pytest.fixture(autouse=True)
def test_key(monkeypatch):
    monkeypatch.setenv("LEDGER_KEY", Fernet.generate_key().decode())


def generate(out: Path, seed: int) -> Path:
    subprocess.run([sys.executable, str(GENERATOR), "--seed", str(seed), "--scale", "small", "--out", str(out)],
                   check=True, capture_output=True)
    return out


def run(db: Path, *args: str) -> int:
    return main(["--db", str(db), "--schemas", str(SCHEMAS), *args])


def read_reports(folder: Path) -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(folder.iterdir())}


@pytest.fixture(scope="session")
def seed_data(tmp_path_factory):
    """Generated datasets, cached for the whole test session."""
    cache: dict[int, Path] = {}

    def get(seed: int) -> Path:
        if seed not in cache:
            cache[seed] = generate(tmp_path_factory.mktemp(f"seed{seed}"), seed)
        return cache[seed]

    return get
