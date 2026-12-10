"""
Value normalisation rules from the spec: headers, phones, dates, decimals, enums, timestamps.

Every function returns the normalised value, or None when the input is invalid.
They are pure functions (no database, no I/O) so they are easy to unit-test.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

IST = timezone(timedelta(hours=5, minutes=30))

_SEPARATORS = re.compile(r"[_\s]+")


def normalize_header(header: str) -> str:
    """'  Mobile_No ' -> 'mobile no': lower-case, trim, runs of '_'/whitespace -> one space."""
    return _SEPARATORS.sub(" ", header.strip().lower()).strip()


# ------------------------------------------------------------------ phone
_NON_DIGIT = re.compile(r"\D")


def normalize_phone(raw: str) -> str | None:
    """
    Indian mobile -> '+91XXXXXXXXXX', or None if invalid.
    Strip non-digits; 12 digits starting '91' -> drop it; 11 digits starting '0' -> drop it;
    valid only if exactly 10 digits starting with 6-9.
    """
    digits = _NON_DIGIT.sub("", raw or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "6789":
        return "+91" + digits
    return None


# ------------------------------------------------------------------ date
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_ISO_DATE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DAY_FIRST = re.compile(r"^(\d{1,2})([/-])(\d{1,2})\2(\d{4})$")  # DD/MM/YYYY or DD-MM-YYYY
_DAY_MON = re.compile(r"^(\d{1,2})-([A-Za-z]{3})-(\d{4})$")  # DD-Mon-YYYY


def normalize_date(raw: str) -> str | None:
    """Accepts YYYY-MM-DD, DD/MM/YYYY, DD-MM-YYYY, DD-Mon-YYYY (day-first). Returns ISO date."""
    s = raw.strip()
    try:
        if m := _ISO_DATE.match(s):
            y, mo, d = int(m[1]), int(m[2]), int(m[3])
        elif m := _DAY_FIRST.match(s):
            d, mo, y = int(m[1]), int(m[3]), int(m[4])
        elif m := _DAY_MON.match(s):
            d, y = int(m[1]), int(m[3])
            mo = _MONTHS.get(m[2].lower())
            if mo is None:
                return None
        else:
            return None
        return date(y, mo, d).isoformat()  # raises ValueError for impossible dates like 31/02
    except ValueError:
        return None


# ------------------------------------------------------------------ decimal
_CURRENCY_PREFIX = re.compile(r"^(?:₹|rs\.?|inr)\s*", re.IGNORECASE)
_PLAIN_NUMBER = re.compile(r"^\d+(?:\.\d+)?$")


def normalize_decimal(raw: str) -> str | None:
    """'₹28,397' / 'Rs. 24787' / 'INR 18678.3' -> '28397.00'. Must be >= 0; 2 places, half-up."""
    s = _CURRENCY_PREFIX.sub("", raw.strip()).replace(",", "").strip()
    if not _PLAIN_NUMBER.match(s):  # rejects '-', 'N/A', negatives, words, '1e5'
        return None
    try:
        return str(Decimal(s).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None


# ------------------------------------------------------------------ enum / string
def normalize_enum(raw: str, values: list[str]) -> str | None:
    v = raw.strip().lower()
    return v if v in {x.lower() for x in values} else None


# ------------------------------------------------------------------ timestamps
def parse_timestamp(raw: str) -> datetime | None:
    """
    Event timestamps: UTC ('...Z'), with offset ('...+05:30'), or naive ('2026-10-03 10:01:00').
    Naive means IST. Returns an aware datetime, or None if unparseable.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt


def mask_phone(canonical: str) -> str:
    """'+919876543210' -> '+91******3210'."""
    return "+91******" + canonical[-4:]
