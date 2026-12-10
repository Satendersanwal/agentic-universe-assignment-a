"""
Workflow lead schemas and the disposition catalogue, plus row validation.

validate_row() implements the "Lead files" rules exactly:
  - walk fields in schema order; the FIRST failure is the row's single rejection reason
      required + missing        -> missing_required:<field>
      phone present but invalid -> invalid_phone
  - an optional field that is present but invalid -> stored as null, one field warning
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path

from .normalize import (
    normalize_date, normalize_decimal, normalize_enum, normalize_header, normalize_phone,
)


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    required: bool = False
    pii: bool = False
    reference: bool = False
    values: tuple[str, ...] = ()
    default: str | None = None
    aliases: tuple[str, ...] = ()


@dataclass
class WorkflowSchema:
    workflow_id: str
    fields: list[Field]
    _by_header: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for f in self.fields:
            for name in (f.name, *f.aliases):
                self._by_header.setdefault(normalize_header(name), f.name)

    @property
    def phone_field(self) -> str:
        return next(f.name for f in self.fields if f.type == "phone")

    @property
    def reference_field(self) -> str:
        return next(f.name for f in self.fields if f.reference)

    @property
    def pii_fields(self) -> list[str]:
        return [f.name for f in self.fields if f.pii]

    def map_headers(self, headers: list[str]) -> dict[int, str]:
        """Column index -> field name. Unknown columns are ignored; if two columns map to the
        same field, the first (left-most) one wins."""
        mapping: dict[int, str] = {}
        for idx, header in enumerate(headers):
            name = self._by_header.get(normalize_header(header))
            if name and name not in mapping.values():
                mapping[idx] = name
        return mapping


def load_schemas(schema_dir: Path) -> dict[str, WorkflowSchema]:
    schemas = {}
    for path in sorted(schema_dir.glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        fields = [
            Field(name=f["name"], type=f["type"], required=f.get("required", False), pii=f.get("pii", False),
                  reference=f.get("reference", False), values=tuple(f.get("values", ())),
                  default=f.get("default"), aliases=tuple(f.get("aliases", ())))
            for f in doc["fields"]
        ]
        schemas[doc["workflow_id"]] = WorkflowSchema(doc["workflow_id"], fields)
    return schemas


def load_dispositions(schema_dir: Path) -> list[dict]:
    with open(schema_dir / "dispositions.csv", newline="", encoding="utf-8") as f:
        return [
            {"workflow_id": r["workflow_id"], "code": r["code"], "label": r["label"],
             "is_terminal": r["is_terminal"].strip().lower() == "true",
             "is_success": r["is_success"].strip().lower() == "true"}
            for r in csv.DictReader(f)
        ]


def _convert(f: Field, value: str) -> str | None:
    if f.type == "phone":
        return normalize_phone(value)
    if f.type == "date":
        return normalize_date(value)
    if f.type == "decimal":
        return normalize_decimal(value)
    if f.type == "enum":
        return normalize_enum(value, list(f.values))
    return value  # string: already trimmed


@dataclass
class RowResult:
    reason: str | None  # rejection reason, or None if the row is a valid lead
    values: dict[str, str | None]  # normalised values (None = missing or invalid optional)
    warnings: int


def validate_row(schema: WorkflowSchema, raw: dict[str, str]) -> RowResult:
    values: dict[str, str | None] = {}
    warnings = 0
    for f in schema.fields:  # schema order decides which failure is reported
        value = (raw.get(f.name) or "").strip()
        if not value:
            if f.required:
                return RowResult(f"missing_required:{f.name}", {}, 0)
            values[f.name] = None
            continue
        converted = _convert(f, value)
        if converted is None:
            if f.type == "phone":
                return RowResult("invalid_phone", {}, 0)
            if f.required:  # not possible with the given schemas; see SUBMISSION.md
                return RowResult(f"invalid:{f.name}", {}, 0)
            warnings += 1
        values[f.name] = converted
    return RowResult(None, values, warnings)
