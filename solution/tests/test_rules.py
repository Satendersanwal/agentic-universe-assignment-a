"""Unit tests for the value rules most likely to break: headers, phones, dates, decimals, rows."""

from __future__ import annotations

import pytest

from au_ledger.normalize import (
    mask_phone, normalize_date, normalize_decimal, normalize_enum, normalize_header, normalize_phone,
    parse_timestamp,
)
from au_ledger.schema import load_schemas, validate_row

from .conftest import SCHEMAS


@pytest.mark.parametrize("raw, expected", [
    ("Mobile No", "mobile no"), ("  Policy_Number ", "policy number"), ("mobile__ \t no", "mobile no"),
    ("INSURED   NAME", "insured name"),
])
def test_header_normalisation(raw, expected):
    assert normalize_header(raw) == expected


@pytest.mark.parametrize("raw", [
    "9876543210", "+91 98765 43210", "09876543210", "91-98765-43210", "(+91) 9876543210", "+919876543210",
])
def test_phone_all_generator_formats(raw):
    assert normalize_phone(raw) == "+919876543210"


@pytest.mark.parametrize("raw", [
    "987654321",          # 9 digits
    "5876543210",         # must start with 6-9
    "022-2345-6789",      # landline
    "N/A", "", "+1 415 555 0134",
    "919876543210 1",     # 13 digits
    "1919876543210",
])
def test_phone_invalid(raw):
    assert normalize_phone(raw) is None


@pytest.mark.parametrize("raw, expected", [
    ("2026-10-05", "2026-10-05"), ("05/10/2026", "2026-10-05"), ("05-10-2026", "2026-10-05"),
    ("05-Oct-2026", "2026-10-05"), ("05-OCT-2026", "2026-10-05"), ("29/02/2028", "2028-02-29"),
])
def test_dates_are_day_first(raw, expected):
    assert normalize_date(raw) == expected


@pytest.mark.parametrize("raw", ["31/02/2026", "2026-13-01", "soon", "TBD", "29/02/2026", "05-Okt-2026", "10/5/26"])
def test_invalid_dates(raw):
    assert normalize_date(raw) is None


@pytest.mark.parametrize("raw, expected", [
    ("4737.14", "4737.14"), ("12000", "12000.00"), ("₹28,397", "28397.00"), ("Rs. 24787", "24787.00"),
    ("rs24787", "24787.00"), ("INR 18678.3", "18678.30"), ("inr1,234.567", "1234.57"), ("0.005", "0.01"),
    ("0", "0.00"),
])
def test_decimal(raw, expected):
    assert normalize_decimal(raw) == expected


@pytest.mark.parametrize("raw", ["N/A", "-", "twelve thousand", "-500", "₹", "1.2.3", "USD 5"])
def test_invalid_decimal(raw):
    assert normalize_decimal(raw) is None


def test_enum_and_mask():
    assert normalize_enum(" HI ", ["en", "hi"]) == "hi"
    assert normalize_enum("Hindi", ["en", "hi"]) is None
    assert mask_phone("+919876543210") == "+91******3210"


def test_timestamps_naive_means_ist():
    utc = parse_timestamp("2026-10-03T04:31:00Z")
    offset = parse_timestamp("2026-10-03T10:01:00+05:30")
    naive = parse_timestamp("2026-10-03 10:01:00")
    assert utc == offset == naive
    assert parse_timestamp("yesterday") is None and parse_timestamp(None) is None


# ---------------------------------------------------------------- row validation
@pytest.fixture(scope="module")
def motor():
    return load_schemas(SCHEMAS)["motor_renewal"]


def row(**kw):
    base = {"customer_name": "Asha Rao", "phone": "9876543210", "policy_number": "MOT/1",
            "policy_expiry": "05/10/2026", "premium_amount": "₹1,000", "preferred_language": "hi"}
    return {**base, **kw}


def test_valid_row(motor):
    r = validate_row(motor, row())
    assert r.reason is None and r.warnings == 0
    assert r.values["phone"] == "+919876543210" and r.values["policy_expiry"] == "2026-10-05"


def test_first_failure_in_schema_order_wins(motor):
    # customer_name comes before phone in the schema, so it is the reason even though phone is bad too
    assert validate_row(motor, row(customer_name=" ", phone="N/A")).reason == "missing_required:customer_name"
    assert validate_row(motor, row(phone="N/A", policy_number="")).reason == "invalid_phone"
    assert validate_row(motor, row(phone="")).reason == "missing_required:phone"
    assert validate_row(motor, row(policy_number="")).reason == "missing_required:policy_number"


def test_invalid_optional_fields_become_null_with_warnings(motor):
    r = validate_row(motor, row(policy_expiry="31/02/2026", premium_amount="N/A", preferred_language="Hindi"))
    assert r.reason is None and r.warnings == 3
    assert r.values["policy_expiry"] is None and r.values["preferred_language"] is None


def test_alias_headers_map_to_fields(motor):
    cols = motor.map_headers(["Language", "Insured Name", "Policy No", "Mobile No", "Expiry Date", "Premium", "agent_notes"])
    assert cols == {0: "preferred_language", 1: "customer_name", 2: "policy_number", 3: "phone",
                    4: "policy_expiry", 5: "premium_amount"}
