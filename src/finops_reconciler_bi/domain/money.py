"""Strict Decimal monetary primitives for FinOps accounting.

Raw Python floats and booleans are explicitly rejected with TypeError so IEEE-754
binary rounding bugs (such as 1000.0 * 1.001 == 1000.9999999999999) cannot silently
corrupt tolerance boundaries, bank balance identities, or BI KPI rollups.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

_CURRENCY_CLEAN_RE = re.compile(r"[€$£\s]|EUR|USD|GBP", re.IGNORECASE)
_VALID_NUMERIC_CHARS_RE = re.compile(r"^[0-9.,]+$")
_EU_MIXED_RE = re.compile(r"^\d{1,3}(?:\.\d{3})+,\d{1,4}$")
_US_MIXED_RE = re.compile(r"^\d{1,3}(?:,\d{3})+\.\d{1,4}$")
_EU_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:\.\d{3})+$")
_US_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:,\d{3})+$")


def to_decimal(value: Decimal | int | str) -> Decimal:
    """Convert an exact value (Decimal, int, or monetary string) to Decimal.

    Raises:
        TypeError: if ``value`` is a ``float`` or ``bool``.
        ValueError: if ``value`` cannot be parsed as a finite monetary value.
    """
    if isinstance(value, bool):
        raise TypeError("Booleans are not valid monetary values.")
    if isinstance(value, float):
        raise TypeError(
            f"Raw float ({value!r}) is forbidden in the FinOps accounting core; "
            "pass Decimal, int, or str instead."
        )
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"Non-finite Decimal is not allowed: {value!r}")
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        return parse_money_str(value)
    raise TypeError(f"Unsupported monetary input type: {type(value).__name__}")


def parse_money_str(raw: str) -> Decimal:
    """Parse European ('1.250,00 EUR', '-50,00', '(450,00)') or US ('$1,250.00') strings strictly.

    Strings with embedded free-text notes (e.g. '1.250,00 (pte)'), malformed thousands
    grouping (e.g. dates like '31.03.2026' or '12,34,56'), or double signs ('(-100)')
    raise ValueError so they are routed to quarantine instead of silently becoming 0.0
    or corrupted numbers.
    """
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Empty monetary string.")

    negative = False
    paren_negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        paren_negative = True
        cleaned = cleaned[1:-1].strip()

    cleaned = cleaned.replace("\u00a0", "").replace("'", "")
    cleaned = _CURRENCY_CLEAN_RE.sub("", cleaned)

    if cleaned.startswith(("-", "+")):
        if paren_negative:
            raise ValueError(f"Invalid double-sign monetary string: {raw!r}")
        if cleaned.startswith("-"):
            negative = True
        cleaned = cleaned[1:]

    if not cleaned or not _VALID_NUMERIC_CHARS_RE.match(cleaned):
        raise ValueError(f"Invalid monetary string (unexpected characters): {raw!r}")

    has_comma = "," in cleaned
    has_dot = "." in cleaned

    if has_comma and has_dot:
        if _EU_MIXED_RE.match(cleaned):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        elif _US_MIXED_RE.match(cleaned):
            cleaned = cleaned.replace(",", "")
        else:
            raise ValueError(f"Malformed mixed-separator monetary string: {raw!r}")
    elif has_comma:
        parts = cleaned.split(",")
        if any(not p for p in parts):
            raise ValueError(f"Malformed comma-separated monetary string: {raw!r}")
        if len(parts) > 2:
            if not _US_THOUSANDS_RE.match(cleaned):
                raise ValueError(f"Malformed thousands grouping in monetary string: {raw!r}")
            cleaned = "".join(parts)
        elif len(parts[1]) == 3 and 1 <= len(parts[0]) <= 3 and parts[0] != "0":
            cleaned = "".join(parts)
        elif 1 <= len(parts[1]) <= 4:
            cleaned = f"{parts[0]}.{parts[1]}"
        else:
            raise ValueError(f"Malformed decimal/thousands comma in monetary string: {raw!r}")
    elif has_dot:
        parts = cleaned.split(".")
        if any(not p for p in parts):
            raise ValueError(f"Malformed dot-separated monetary string: {raw!r}")
        if len(parts) > 2:
            if not _EU_THOUSANDS_RE.match(cleaned):
                raise ValueError(f"Malformed thousands grouping (possible date/garbage): {raw!r}")
            cleaned = "".join(parts)

    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Cannot parse monetary string {raw!r} (normalized: {cleaned!r})") from exc

    if not dec.is_finite():
        raise ValueError(f"Non-finite monetary value: {raw!r}")

    return -dec if negative else dec


def quantize_cents(value: Decimal | int | str) -> Decimal:
    """Round strictly using accounting ROUND_HALF_UP to 2 decimal places."""
    return to_decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def cents_to_decimal(cents: int) -> Decimal:
    """Convert integer cents (e.g. Norma 43 fixed-width 14-digit field) to exact Decimal."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError(f"cents must be an exact int, got {type(cents).__name__}")
    return (Decimal(cents) / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)


def decimal_to_cents(value: Decimal | int | str) -> int:
    """Convert an exact monetary value to integer cents using ROUND_HALF_UP."""
    quantized = quantize_cents(value)
    return int((quantized * Decimal("100")).to_integral_exact())


def pct_of(base: Decimal | int | str, rate_fraction: Decimal | int | str) -> Decimal:
    """Compute exact fraction of base rounded to cents (e.g. pct_of('1000', '0.001') == Decimal('1.00'))."""
    return quantize_cents(to_decimal(base) * to_decimal(rate_fraction))


def within_tolerance(
    actual: Decimal | int | str,
    expected: Decimal | int | str,
    tolerance: Decimal | int | str,
) -> bool:
    """Return True iff abs(actual - expected) <= tolerance using exact Decimal math."""
    return abs(to_decimal(actual) - to_decimal(expected)) <= to_decimal(tolerance)
