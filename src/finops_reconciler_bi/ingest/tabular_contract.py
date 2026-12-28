"""Strict CSV/Excel tabular ingestion with schema contracts, UTC->Europe/Madrid conversion, and quarantine.

Zero silent drops:
- Header drift raises FOP-SCHEMA-001 instead of inserting NULL columns.
- Unparseable amounts (e.g. '1.250,00 (pte)') or truncated dates (e.g. real Chicago Socrata '2009')
  are routed intact to quarantine_rows with exact reason_code and raw_payload_json.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import openpyxl

from finops_reconciler_bi.domain.models import (
    BudgetMonthlyRow,
    CanonicalBankTxn,
    LedgerEntry,
    PublicPaymentRow,
    QuarantineRow,
)
from finops_reconciler_bi.domain.money import decimal_to_cents, quantize_cents, to_decimal
from finops_reconciler_bi.domain.vendor_norm import normalize_vendor_key, resolve_vendor_group
from finops_reconciler_bi.errors import err_schema_header_drift
from finops_reconciler_bi.ingest.sign_detector import (
    apply_signed_amount,
    assign_statement_dedup_keys,
    detect_sign_convention,
)

_YEAR_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_VALID_DOC_TYPES: tuple[str, ...] = ("INVOICE", "CREDIT_NOTE", "PAYMENT", "EXPENSE", "REVENUE")
_VALID_PAYMENT_METHODS: tuple[str, ...] = ("BANK", "CASH", "CARD", "SEPA_BATCH")

# Statutory pension, retirement, welfare & intergovernmental entities excluded from SA1-SA4
STATUTORY_VENDOR_KEYWORDS: tuple[str, ...] = (
    "ANNUITY AND BENEFIT FUND",
    "PENSION FUND",
    "RETIREMENT BOARD",
    "RETIREMENT SOLUTION",
    "WELFARE FUND",
    "COUNTY TREASURER",
    "SECRETARY OF STATE",
    "ELECTION ADMINISTRATION FUND",
)
SENTINEL_AMOUNT_THRESHOLD = Decimal("99999999.00")


@dataclass(frozen=True)
class TabularContract:
    name: str
    required_columns: tuple[str, ...]
    optional_columns: tuple[str, ...] = ()
    column_aliases: dict[str, str] = field(default_factory=dict)


BANK_CSV_CONTRACT = TabularContract(
    name="bank_csv",
    required_columns=("account_id", "booking_timestamp", "amount", "currency", "counterparty", "bank_ref"),
    optional_columns=("value_date", "direction", "end_to_end_id", "concept"),
)

LEDGER_CONTRACT = TabularContract(
    name="erp_ledger",
    required_columns=("entry_id", "account_id", "booking_date", "amount", "currency", "vendor_name", "department_id"),
    optional_columns=(
        "doc_type",
        "due_date",
        "payment_date",
        "po_number",
        "po_amount",
        "invoice_ref",
        "payment_ref",
        "department_name",
        "payment_method",
        "batch_ref",
    ),
)

BUDGET_CONTRACT = TabularContract(
    name="budget_monthly",
    required_columns=("year_month", "department_id", "department_name", "budget_amount", "currency"),
)

CHICAGO_PUBLIC_CONTRACT = TabularContract(
    name="chicago_public_payments",
    required_columns=("amount", "check_date", "vendor_name"),
    optional_columns=("payment_id", "voucher_number", "department_name", "contract_number"),
)


def _decode_csv_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def read_tabular_rows(path: Path | str, *, sheet_name: str | None = None) -> tuple[list[str], list[dict[str, str]]]:
    """Read raw headers and stringified row dicts from CSV or Excel (.xlsx) without float coercion."""
    file_path = Path(path)
    suffix = file_path.suffix.lower()

    if suffix in (".xlsx", ".xlsm"):
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        try:
            ws = wb[sheet_name] if sheet_name else wb.active
            assert ws is not None
            it = ws.iter_rows(values_only=True)
            header_row = next(it, None)
            if not header_row:
                return ([], [])
            headers = [str(c).strip() if c is not None else "" for c in header_row]
            rows: list[dict[str, str]] = []
            for vals in it:
                if all(v is None or str(v).strip() == "" for v in vals):
                    continue
                row_dict: dict[str, str] = {}
                for h, v in zip(headers, vals, strict=False):
                    if not h:
                        continue
                    if isinstance(v, (datetime, date)):
                        row_dict[h] = v.isoformat()
                    elif v is None:
                        row_dict[h] = ""
                    elif isinstance(v, float) and math.isfinite(v):
                        # Avoid scientific notation (e.g. 1e-05) returned by openpyxl numeric cells
                        row_dict[h] = format(Decimal(str(v)), "f")
                    else:
                        row_dict[h] = str(v).strip()
                rows.append(row_dict)
            return (headers, rows)
        finally:
            wb.close()

    text = _decode_csv_bytes(file_path.read_bytes())
    return read_csv_text_rows(text)


def read_csv_text_rows(text: str) -> tuple[list[str], list[dict[str, str]]]:
    """Read raw CSV text into headers and stripped string rows."""
    first_line = next((ln for ln in text.splitlines() if ln.strip()), "")
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    headers = [h.strip() for h in (reader.fieldnames or []) if h is not None]
    rows: list[dict[str, str]] = []
    for raw_row in reader:
        cleaned = {
            k.strip(): (v.strip() if isinstance(v, str) else "")
            for k, v in raw_row.items()
            if k is not None
        }
        if any(cleaned.values()):
            rows.append(cleaned)
    return (headers, rows)


def validate_contract_headers(
    actual_headers: list[str],
    contract: TabularContract,
    *,
    source_file: str,
    column_overrides: dict[str, str] | None = None,
    enforce_contract: bool = True,
) -> dict[str, str]:
    """Map canonical column names to actual file headers, raising FOP-SCHEMA-001 on header drift."""
    norm_actual = {h.strip().lower(): h for h in actual_headers}
    overrides = {k.strip().lower(): v.strip().lower() for k, v in (column_overrides or {}).items()}
    aliases = {k.strip().lower(): v.strip().lower() for k, v in contract.column_aliases.items()}

    col_map: dict[str, str] = {}
    missing: list[str] = []

    all_cols = (*contract.required_columns, *contract.optional_columns)
    for canon in all_cols:
        canon_low = canon.lower()
        target_low = overrides.get(canon_low, aliases.get(canon_low, canon_low))
        if target_low in norm_actual:
            col_map[canon] = norm_actual[target_low]
        elif canon_low in norm_actual:
            col_map[canon] = norm_actual[canon_low]
        elif canon in contract.required_columns:
            missing.append(canon)

    if missing and enforce_contract:
        raise err_schema_header_drift(source_file, missing, actual_headers)

    return col_map


def parse_booking_date_or_timestamp(
    raw: str,
    *,
    local_timezone: str = "Europe/Madrid",
    convert_utc_to_local: bool = True,
    date_format_hint: Literal["auto", "us", "eu"] = "auto",
) -> tuple[date, str | None]:
    """Parse strict ISO/EU/US date or UTC timestamp, converting UTC -> Europe/Madrid before cutoff."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Empty date value.")

    # ISO timestamp with time component (e.g. '2026-03-31T22:30:00Z' or '+00:00')
    if "T" in cleaned or (len(cleaned) > 10 and ":" in cleaned):
        iso = cleaned.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            if convert_utc_to_local:
                local_dt = dt.astimezone(ZoneInfo(local_timezone))
                return (local_dt.date(), cleaned)
            return (dt.date(), cleaned)
        return (dt.date(), None)

    # ISO YYYY-MM-DD
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        return (date.fromisoformat(cleaned), None)

    # Slash dates: MM/DD/YYYY (US) or DD/MM/YYYY (EU)
    if "/" in cleaned:
        parts = cleaned.split("/")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            raise ValueError(f"Malformed slash date: {raw!r}")
        p0, p1, p2 = int(parts[0]), int(parts[1]), int(parts[2])
        if len(parts[2]) != 4:
            raise ValueError(f"Expected 4-digit year in date: {raw!r}")
        if date_format_hint == "us":
            return (date(p2, p0, p1), None)
        if date_format_hint == "eu":
            return (date(p2, p1, p0), None)
        # Auto disambiguation
        if p0 > 12:
            return (date(p2, p1, p0), None)
        if p1 > 12:
            return (date(p2, p0, p1), None)
        return (date(p2, p1, p0), None)

    raise ValueError(f"Truncated or unsupported date format: {raw!r}")


def _make_quarantine(
    source_file: str,
    source_format: str,
    row_number: int,
    reason_code: str,
    reason_detail: str,
    raw_row: dict[str, Any],
) -> QuarantineRow:
    return QuarantineRow(
        quarantine_id=f"q-{Path(source_file).stem}-{row_number:05d}",
        source_file=source_file,
        source_format=source_format,
        row_number=row_number,
        reason_code=reason_code,
        reason_detail=reason_detail,
        raw_payload_json=json.dumps(raw_row, ensure_ascii=False, sort_keys=True),
    )


def ingest_bank_tabular_rows(
    headers: list[str],
    rows: list[dict[str, str]],
    *,
    source_file: str,
    source_format: Literal["csv", "excel"] = "csv",
    local_timezone: str = "Europe/Madrid",
    convert_utc_to_local: bool = True,
    enforce_contract: bool = True,
    strict_quarantine: bool = True,
    column_overrides: dict[str, str] | None = None,
    opening_balance: Decimal | None = None,
    closing_balance: Decimal | None = None,
    alias_map: dict[str, str] | None = None,
) -> tuple[list[CanonicalBankTxn], list[QuarantineRow]]:
    """Ingest bank CSV/Excel rows with strict header validation, sign auto-detection, and quarantine."""
    col_map = validate_contract_headers(
        headers,
        BANK_CSV_CONTRACT,
        source_file=source_file,
        column_overrides=column_overrides,
        enforce_contract=enforce_contract,
    )

    # First pass: validate amounts and dates, routing corrupted rows to quarantine
    valid_staged: list[tuple[int, dict[str, str], date, str | None, date | None, Decimal, str | None]] = []
    quarantine: list[QuarantineRow] = []

    for row_idx, row in enumerate(rows, start=2):
        acct = row.get(col_map.get("account_id", "account_id"), "").strip()
        ts_raw = row.get(col_map.get("booking_timestamp", "booking_timestamp"), "").strip()
        amt_raw = row.get(col_map.get("amount", "amount"), "").strip()
        dir_raw = row.get(col_map["direction"], "").strip() if "direction" in col_map else None

        if not acct:
            quarantine.append(
                _make_quarantine(
                    source_file, source_format, row_idx, "MISSING_REQUIRED_VALUE", "account_id vacio", row
                )
            )
            continue

        try:
            booking_date, raw_utc = parse_booking_date_or_timestamp(
                ts_raw,
                local_timezone=local_timezone,
                convert_utc_to_local=convert_utc_to_local,
            )
        except ValueError as exc:
            quarantine.append(
                _make_quarantine(source_file, source_format, row_idx, "INVALID_DATE", str(exc), row)
            )
            continue

        val_date: date | None = booking_date
        if "value_date" in col_map and row.get(col_map["value_date"], "").strip():
            try:
                val_date, _ = parse_booking_date_or_timestamp(
                    row[col_map["value_date"]],
                    local_timezone=local_timezone,
                    convert_utc_to_local=convert_utc_to_local,
                )
            except ValueError:
                val_date = booking_date

        try:
            raw_amt = quantize_cents(to_decimal(amt_raw))
        except (ValueError, TypeError) as exc:
            if strict_quarantine:
                quarantine.append(
                    _make_quarantine(source_file, source_format, row_idx, "INVALID_AMOUNT", str(exc), row)
                )
                continue
            # Mutated unsafe fallback (only used when selftest disables strict_quarantine)
            raw_amt = Decimal("0.00")

        valid_staged.append((row_idx, row, booking_date, raw_utc, val_date, raw_amt, dir_raw))

    convention = detect_sign_convention(
        [item[5] for item in valid_staged],
        [item[6] for item in valid_staged] if "direction" in col_map else None,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
    )

    txns: list[CanonicalBankTxn] = []
    for row_idx, row, booking_date, raw_utc, val_date, raw_amt, dir_raw in valid_staged:
        signed_amt, direction = apply_signed_amount(
            raw_amt, direction_token=dir_raw, convention=convention
        )
        cp = row.get(col_map.get("counterparty", "counterparty"), "").strip()
        v_key, v_grp, _ = resolve_vendor_group(cp, alias_map)
        bank_ref = row.get(col_map.get("bank_ref", "bank_ref"), "").strip()
        e2e = row.get(col_map["end_to_end_id"], "").strip() if "end_to_end_id" in col_map else ""
        concept = row.get(col_map["concept"], "").strip() if "concept" in col_map else cp
        ccy = (row.get(col_map.get("currency", "currency"), "EUR") or "EUR").strip().upper()

        txns.append(
            CanonicalBankTxn(
                txn_id=f"{source_format}-{Path(source_file).stem}-{row_idx:04d}",
                dedup_key="",
                account_id=row.get(col_map.get("account_id", "account_id"), "").strip(),
                booking_date=booking_date,
                value_date=val_date,
                amount=signed_amt,
                amount_cents=decimal_to_cents(signed_amt),
                currency=ccy,
                direction=direction,
                bank_ref=bank_ref,
                end_to_end_id=e2e,
                counterparty_raw=cp,
                vendor_key=v_key,
                vendor_group=v_grp,
                concept=concept,
                source_format=source_format,
                source_file=source_file,
                raw_timestamp_utc=raw_utc,
            )
        )

    return (assign_statement_dedup_keys(txns), quarantine)


def ingest_bank_tabular_file(
    path: Path | str,
    *,
    sheet_name: str | None = None,
    local_timezone: str = "Europe/Madrid",
    convert_utc_to_local: bool = True,
    enforce_contract: bool = True,
    strict_quarantine: bool = True,
    column_overrides: dict[str, str] | None = None,
    opening_balance: Decimal | None = None,
    closing_balance: Decimal | None = None,
    alias_map: dict[str, str] | None = None,
) -> tuple[list[CanonicalBankTxn], list[QuarantineRow]]:
    file_path = Path(path)
    source_format: Literal["csv", "excel"] = (
        "excel" if file_path.suffix.lower() in (".xlsx", ".xlsm") else "csv"
    )
    headers, rows = read_tabular_rows(file_path, sheet_name=sheet_name)
    return ingest_bank_tabular_rows(
        headers,
        rows,
        source_file=file_path.name,
        source_format=source_format,
        local_timezone=local_timezone,
        convert_utc_to_local=convert_utc_to_local,
        enforce_contract=enforce_contract,
        strict_quarantine=strict_quarantine,
        column_overrides=column_overrides,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
        alias_map=alias_map,
    )


def ingest_ledger_file(
    path: Path | str,
    *,
    sheet_name: str | None = None,
    local_timezone: str = "Europe/Madrid",
    convert_utc_to_local: bool = True,
    enforce_contract: bool = True,
    column_overrides: dict[str, str] | None = None,
    alias_map: dict[str, str] | None = None,
) -> tuple[list[LedgerEntry], list[QuarantineRow]]:
    """Ingest ERP ledger CSV/Excel into strict LedgerEntry records + quarantine rows."""
    file_path = Path(path)
    source_format = "excel" if file_path.suffix.lower() in (".xlsx", ".xlsm") else "csv"
    headers, rows = read_tabular_rows(file_path, sheet_name=sheet_name)
    col_map = validate_contract_headers(
        headers,
        LEDGER_CONTRACT,
        source_file=file_path.name,
        column_overrides=column_overrides,
        enforce_contract=enforce_contract,
    )

    entries: list[LedgerEntry] = []
    quarantine: list[QuarantineRow] = []

    for row_idx, row in enumerate(rows, start=2):
        entry_id = row.get(col_map.get("entry_id", "entry_id"), "").strip()
        acct = row.get(col_map.get("account_id", "account_id"), "").strip()
        dt_raw = row.get(col_map.get("booking_date", "booking_date"), "").strip()
        amt_raw = row.get(col_map.get("amount", "amount"), "").strip()
        vendor_raw = row.get(col_map.get("vendor_name", "vendor_name"), "").strip()
        dept_id = row.get(col_map.get("department_id", "department_id"), "").strip() or "UNASSIGNED"
        dept_name = (
            row.get(col_map["department_name"], "").strip()
            if "department_name" in col_map
            else dept_id
        ) or dept_id

        if not entry_id or not acct:
            quarantine.append(
                _make_quarantine(
                    file_path.name,
                    source_format,
                    row_idx,
                    "MISSING_REQUIRED_VALUE",
                    "entry_id o account_id vacio",
                    row,
                )
            )
            continue

        try:
            b_date, _ = parse_booking_date_or_timestamp(
                dt_raw,
                local_timezone=local_timezone,
                convert_utc_to_local=convert_utc_to_local,
            )
        except ValueError as exc:
            quarantine.append(
                _make_quarantine(file_path.name, source_format, row_idx, "INVALID_DATE", str(exc), row)
            )
            continue

        try:
            amt = quantize_cents(to_decimal(amt_raw))
        except (ValueError, TypeError) as exc:
            quarantine.append(
                _make_quarantine(file_path.name, source_format, row_idx, "INVALID_AMOUNT", str(exc), row)
            )
            continue

        po_amt: Decimal | None = None
        if "po_amount" in col_map and row.get(col_map["po_amount"], "").strip():
            try:
                po_amt = quantize_cents(to_decimal(row[col_map["po_amount"]]))
            except (ValueError, TypeError) as exc:
                quarantine.append(
                    _make_quarantine(
                        file_path.name, source_format, row_idx, "INVALID_PO_AMOUNT", str(exc), row
                    )
                )
                continue

        due_dt: date | None = None
        if "due_date" in col_map and row.get(col_map["due_date"], "").strip():
            try:
                due_dt, _ = parse_booking_date_or_timestamp(
                    row[col_map["due_date"]],
                    local_timezone=local_timezone,
                    convert_utc_to_local=convert_utc_to_local,
                )
            except ValueError:
                due_dt = None

        pay_dt: date | None = None
        if "payment_date" in col_map and row.get(col_map["payment_date"], "").strip():
            try:
                pay_dt, _ = parse_booking_date_or_timestamp(
                    row[col_map["payment_date"]],
                    local_timezone=local_timezone,
                    convert_utc_to_local=convert_utc_to_local,
                )
            except ValueError:
                pay_dt = None

        v_key, v_grp, _ = resolve_vendor_group(vendor_raw, alias_map)
        raw_doc_type = (
            row.get(col_map["doc_type"], "").strip().upper() if "doc_type" in col_map else ""
        )
        if not raw_doc_type:
            doc_type: Literal["INVOICE", "CREDIT_NOTE", "PAYMENT", "EXPENSE", "REVENUE"] = "INVOICE"
        elif raw_doc_type in _VALID_DOC_TYPES:
            doc_type = raw_doc_type  # type: ignore[assignment]
        else:
            quarantine.append(
                _make_quarantine(
                    file_path.name,
                    source_format,
                    row_idx,
                    "INVALID_DOC_TYPE",
                    f"doc_type invalido fuera de contrato: {raw_doc_type!r}",
                    row,
                )
            )
            continue

        raw_method = (
            row.get(col_map["payment_method"], "").strip().upper()
            if "payment_method" in col_map
            else ""
        )
        if not raw_method:
            method: Literal["BANK", "CASH", "CARD", "SEPA_BATCH"] = "BANK"
        elif raw_method in _VALID_PAYMENT_METHODS:
            method = raw_method  # type: ignore[assignment]
        else:
            quarantine.append(
                _make_quarantine(
                    file_path.name,
                    source_format,
                    row_idx,
                    "INVALID_PAYMENT_METHOD",
                    f"payment_method invalido fuera de contrato: {raw_method!r}",
                    row,
                )
            )
            continue

        entries.append(
            LedgerEntry(
                entry_id=entry_id,
                doc_type=doc_type,
                account_id=acct,
                booking_date=b_date,
                due_date=due_dt,
                payment_date=pay_dt,
                amount=amt,
                amount_cents=decimal_to_cents(amt),
                currency=(row.get(col_map.get("currency", "currency"), "EUR") or "EUR")
                .strip()
                .upper(),
                po_number=row.get(col_map["po_number"], "").strip() if "po_number" in col_map else "",
                po_amount=po_amt,
                invoice_ref=row.get(col_map["invoice_ref"], "").strip()
                if "invoice_ref" in col_map
                else "",
                payment_ref=row.get(col_map["payment_ref"], "").strip()
                if "payment_ref" in col_map
                else "",
                vendor_raw=vendor_raw,
                vendor_key=v_key,
                vendor_group=v_grp,
                department_id=dept_id,
                department_name=dept_name,
                payment_method=method,
                batch_ref=row.get(col_map["batch_ref"], "").strip() if "batch_ref" in col_map else "",
                source_file=file_path.name,
                is_sentinel=abs(amt) >= SENTINEL_AMOUNT_THRESHOLD,
            )
        )

    return (entries, quarantine)


def ingest_budget_file(
    path: Path | str,
    *,
    sheet_name: str | None = None,
    enforce_contract: bool = True,
) -> tuple[list[BudgetMonthlyRow], list[QuarantineRow]]:
    file_path = Path(path)
    source_format = "excel" if file_path.suffix.lower() in (".xlsx", ".xlsm") else "csv"
    headers, rows = read_tabular_rows(file_path, sheet_name=sheet_name)
    col_map = validate_contract_headers(
        headers, BUDGET_CONTRACT, source_file=file_path.name, enforce_contract=enforce_contract
    )

    budgets: list[BudgetMonthlyRow] = []
    quarantine: list[QuarantineRow] = []
    for row_idx, row in enumerate(rows, start=2):
        ym = row.get(col_map.get("year_month", "year_month"), "").strip()
        dept_id = row.get(col_map.get("department_id", "department_id"), "").strip()
        dept_name = row.get(col_map.get("department_name", "department_name"), "").strip() or dept_id
        amt_raw = row.get(col_map.get("budget_amount", "budget_amount"), "").strip()
        ccy = (row.get(col_map.get("currency", "currency"), "EUR") or "EUR").strip().upper()
        if not _YEAR_MONTH_RE.match(ym):
            quarantine.append(
                _make_quarantine(
                    file_path.name, source_format, row_idx, "INVALID_PERIOD", f"year_month={ym!r}", row
                )
            )
            continue
        if not dept_id:
            quarantine.append(
                _make_quarantine(
                    file_path.name, source_format, row_idx, "MISSING_REQUIRED_VALUE", "department_id vacio", row
                )
            )
            continue
        try:
            amt = quantize_cents(to_decimal(amt_raw))
        except (ValueError, TypeError) as exc:
            quarantine.append(
                _make_quarantine(file_path.name, source_format, row_idx, "INVALID_AMOUNT", str(exc), row)
            )
            continue
        budgets.append(
            BudgetMonthlyRow(
                year_month=ym,
                department_id=dept_id,
                department_name=dept_name,
                budget_amount=amt,
                budget_cents=decimal_to_cents(amt),
                currency=ccy,
            )
        )
    return (budgets, quarantine)


def is_statutory_vendor(vendor_name: str) -> bool:
    upper = normalize_vendor_key(vendor_name)
    return any(kw in upper for kw in STATUTORY_VENDOR_KEYWORDS)


def ingest_public_payments(
    rows: list[dict[str, Any]],
    *,
    source_file: str,
    date_format_hint: Literal["auto", "us", "eu"] = "us",
) -> tuple[list[PublicPaymentRow], list[QuarantineRow]]:
    """Ingest real municipal public payment records (Chicago CSV or Socrata JSON) with strict quarantine.

    Handles real-world municipal anomalies:
    - Missing department_name (~51.9% in Chicago sample) -> explicit 'UNASSIGNED' (not dropped)
    - Truncated dates (e.g. real Socrata check_date='2009') -> routed intact to quarantine
    - Sentinel amounts >= $99,999,999 -> flagged is_sentinel=True
    """
    valid: list[PublicPaymentRow] = []
    quarantine: list[QuarantineRow] = []

    for idx, raw in enumerate(rows, start=1):
        # Support both CSV column names and Socrata JSON lowercase keys
        norm = {str(k).strip().lower(): ("" if v is None else str(v).strip()) for k, v in raw.items()}
        payment_id = norm.get("payment_id") or f"pub-{Path(source_file).stem}-{idx:06d}"
        voucher = norm.get("voucher_number", "")
        amt_raw = norm.get("amount", "")
        dt_raw = norm.get("check_date", "")
        dept = norm.get("department_name", "") or "UNASSIGNED"
        contract = norm.get("contract_number", "")
        vendor = norm.get("vendor_name", "")

        if not vendor:
            quarantine.append(
                _make_quarantine(source_file, "public_payments", idx, "MISSING_VENDOR", "vendor_name vacio", norm)
            )
            continue

        try:
            check_dt, _ = parse_booking_date_or_timestamp(
                dt_raw, convert_utc_to_local=False, date_format_hint=date_format_hint
            )
        except ValueError as exc:
            quarantine.append(
                _make_quarantine(
                    source_file,
                    "public_payments",
                    idx,
                    "INVALID_TRUNCATED_DATE",
                    f"Fecha no valida ({dt_raw!r}): {exc}",
                    norm,
                )
            )
            continue

        try:
            amt = quantize_cents(to_decimal(amt_raw))
        except (ValueError, TypeError) as exc:
            quarantine.append(
                _make_quarantine(source_file, "public_payments", idx, "INVALID_AMOUNT", str(exc), norm)
            )
            continue

        v_key = normalize_vendor_key(vendor)
        valid.append(
            PublicPaymentRow(
                payment_id=payment_id,
                voucher_number=voucher,
                amount=amt,
                amount_cents=decimal_to_cents(amt),
                check_date=check_dt,
                department_name=dept,
                contract_number=contract,
                vendor_name=vendor,
                vendor_key=v_key,
                is_statutory=is_statutory_vendor(vendor),
                is_sentinel=abs(amt) >= SENTINEL_AMOUNT_THRESHOLD,
                source_file=source_file,
            )
        )

    return (valid, quarantine)


def ingest_public_payments_file(path: Path | str) -> tuple[list[PublicPaymentRow], list[QuarantineRow]]:
    """Load real Chicago payments from either CSV or Socrata JSON file."""
    file_path = Path(path)
    if file_path.suffix.lower() == ".json":
        payload = json.loads(file_path.read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            raise ValueError(f"Expected JSON array in {file_path}")
        return ingest_public_payments(payload, source_file=file_path.name, date_format_hint="us")

    headers, rows = read_tabular_rows(file_path)
    validate_contract_headers(headers, CHICAGO_PUBLIC_CONTRACT, source_file=file_path.name)
    return ingest_public_payments(rows, source_file=file_path.name, date_format_hint="us")
