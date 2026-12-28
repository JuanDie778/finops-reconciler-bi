"""Tests for tabular schema contracts, quarantine (0 silent drops), timezone cutoff, sign detector, and overlap dedup."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

from finops_reconciler_bi.errors import FinOpsError
from finops_reconciler_bi.ingest.sign_detector import (
    deduplicate_bank_transactions,
    detect_sign_convention,
)
from finops_reconciler_bi.ingest.tabular_contract import (
    ingest_bank_tabular_file,
    ingest_bank_tabular_rows,
    ingest_budget_file,
    ingest_ledger_file,
    ingest_public_payments_file,
    parse_booking_date_or_timestamp,
    read_csv_text_rows,
    read_tabular_rows,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
FIXTURES_SUITE = FIXTURES_DIR / "spanish_bank_suite"


def test_header_drift_raises_schema_error_and_overrides_work() -> None:
    drift_path = FIXTURES_SUITE / "bank_header_drift_trap.csv"
    with pytest.raises(FinOpsError) as exc_info:
        ingest_bank_tabular_file(drift_path)
    assert exc_info.value.detail.code == "FOP-SCHEMA-001"
    assert "booking_timestamp" in exc_info.value.detail.message

    # Explicit client column override allows clean controlled ingestion
    txns, quar = ingest_bank_tabular_file(
        drift_path, column_overrides={"booking_timestamp": "Value_Date"}
    )
    assert len(txns) == 1
    assert len(quar) == 0
    assert txns[0].amount == Decimal("-250.00")


def test_quarantine_preserves_corrupted_bank_notes_and_real_chicago_truncated_dates() -> None:
    txns_p1, quar_p1 = ingest_bank_tabular_file(FIXTURES_SUITE / "bank_bbva_csv_part1.csv")
    assert len(txns_p1) == 2
    assert len(quar_p1) == 1
    assert quar_p1[0].reason_code == "INVALID_AMOUNT"
    assert "pte confirmar" in quar_p1[0].raw_payload_json

    # Real offline Chicago Socrata live sample has real truncated dates like '2009'
    pub_rows, pub_quar = ingest_public_payments_file(FIXTURES_DIR / "chicago_socrata_live_20.json")
    assert len(pub_rows) == 10
    assert len(pub_quar) == 10
    assert all(q.reason_code == "INVALID_TRUNCATED_DATE" for q in pub_quar)
    assert any("2009" in q.reason_detail for q in pub_quar)


def test_utc_to_europe_madrid_dst_and_winter_boundaries() -> None:
    # Summer CEST (UTC+2): 2026-03-31 22:30Z -> 2026-04-01 00:30 Madrid
    dt_cest, raw_utc = parse_booking_date_or_timestamp(
        "2026-03-31T22:30:00Z", local_timezone="Europe/Madrid", convert_utc_to_local=True
    )
    assert dt_cest == date(2026, 4, 1)
    assert raw_utc == "2026-03-31T22:30:00Z"

    # Same day 21:30Z -> 23:30 Madrid (still March!)
    dt_still_mar, _ = parse_booking_date_or_timestamp(
        "2026-03-31T21:30:00Z", local_timezone="Europe/Madrid", convert_utc_to_local=True
    )
    assert dt_still_mar == date(2026, 3, 31)

    # Winter CET (UTC+1): 2026-01-31 23:30Z -> 2026-02-01 00:30 Madrid
    dt_cet, _ = parse_booking_date_or_timestamp(
        "2026-01-31T23:30:00Z", local_timezone="Europe/Madrid", convert_utc_to_local=True
    )
    assert dt_cet == date(2026, 2, 1)


def test_sign_detector_and_overlap_dedup_preserves_same_day_identical_txns() -> None:
    # Unsigned amounts with CARGO/ABONO direction column
    conv_dir = detect_sign_convention(
        [Decimal("500.00"), Decimal("200.00")],
        ["CARGO", "ABONO"],
    )
    assert conv_dir == "unsigned_with_direction"

    # Inverted bank CSV detected via opening/closing balance identity
    conv_inv = detect_sign_convention(
        [Decimal("300.00"), Decimal("-1000.00")],  # debits positive, credits negative
        opening_balance=Decimal("5000.00"),
        closing_balance=Decimal("5700.00"),
    )
    assert conv_inv == "inverted_debits_positive"

    # Overlapping BBVA statements deduplicate 2 repeated rows cleanly
    b1, _ = ingest_bank_tabular_file(FIXTURES_SUITE / "bank_bbva_csv_part1.csv")
    b2, _ = ingest_bank_tabular_file(FIXTURES_SUITE / "bank_bbva_csv_part2_overlap.csv")
    unique, skipped = deduplicate_bank_transactions([b1, b2], enable_overlap_dedup=True)
    assert len(unique) == 3
    assert skipped == 2
    # All CARGO rows must be negative after sign detection
    assert all(t.amount < Decimal("0.00") and t.direction == "DEBIT" for t in unique)

    # Two legitimate identical same-day txns in statement 1 stay BOTH present even when re-uploaded!
    headers = ["account_id", "booking_timestamp", "amount", "currency", "counterparty", "bank_ref"]
    same_day_rows = [
        {
            "account_id": "ES-A",
            "booking_timestamp": "2026-03-10",
            "amount": "-50.00",
            "currency": "EUR",
            "counterparty": "TAXI MADRID",
            "bank_ref": "",
        },
        {
            "account_id": "ES-A",
            "booking_timestamp": "2026-03-10",
            "amount": "-50.00",
            "currency": "EUR",
            "counterparty": "TAXI MADRID",
            "bank_ref": "",
        },
    ]
    stmt_a, _ = ingest_bank_tabular_rows(headers, same_day_rows, source_file="s1.csv")
    stmt_b, _ = ingest_bank_tabular_rows(headers, same_day_rows, source_file="s2.csv")
    merged, skipped2 = deduplicate_bank_transactions([stmt_a, stmt_b], enable_overlap_dedup=True)
    assert len(merged) == 2
    assert skipped2 == 2


def test_spanish_semicolon_csv_excel_scientific_float_and_invalid_budget_period(
    tmp_path: Path,
) -> None:
    # Header-only semicolon CSV and comma-heavy Spanish bank CSV detect ';' delimiter accurately
    h_only, _ = read_csv_text_rows("account_id;booking_timestamp;amount;currency;counterparty;bank_ref")
    assert len(h_only) == 6
    es_csv = (
        "account_id;booking_timestamp;amount;currency;counterparty;bank_ref\n"
        'ES-1;2026-03-10;"-1.250,00";EUR;"PROVEEDOR, S.L., C/ MAYOR, 1, 2, 3, 4";R1\n'
    )
    h_es, r_es = read_csv_text_rows(es_csv)
    assert len(h_es) == 6
    txns_es, q_es = ingest_bank_tabular_rows(h_es, r_es, source_file="es.csv")
    assert len(q_es) == 0 and txns_es[0].amount == Decimal("-1250.00")

    # Excel scientific-notation numeric cell (1e-05) converts cleanly without scientific notation errors
    xlsx = tmp_path / "sci.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["entry_id", "amount"])
    ws.append(["E1", 1e-05])
    ws.append(["E2", 1250.1000000000001])
    wb.save(xlsx)
    _, x_rows = read_tabular_rows(xlsx)
    assert x_rows[0]["amount"] == "0.00001"
    assert x_rows[1]["amount"] == "1250.1"

    # Invalid budget periods ('2026-13', 'abcd-ef') route to quarantine instead of polluting budgets
    bad_b = tmp_path / "bad_budget.csv"
    bad_b.write_text(
        "year_month,department_id,department_name,budget_amount,currency\n"
        "2026-13,OPS,Ops,1000.00,EUR\n"
        "abcd-ef,OPS,Ops,1000.00,EUR\n"
        "2026-03,OPS,Ops,1000.00,EUR\n",
        encoding="utf-8",
    )
    budgets, b_quar = ingest_budget_file(bad_b)
    assert len(budgets) == 1 and budgets[0].year_month == "2026-03"
    assert len(b_quar) == 2 and all(q.reason_code == "INVALID_PERIOD" for q in b_quar)


def test_ledger_ingest_quarantines_invalid_doc_type_and_payment_method(tmp_path: Path) -> None:
    ledger_csv = tmp_path / "ledger_contract.csv"
    ledger_csv.write_text(
        "entry_id,doc_type,account_id,booking_date,amount,currency,vendor_name,department_id,payment_method\n"
        "L-EMPTY,,ES-A,2026-03-10,-100.00,EUR,Proveedor A,OPS,   \n"
        "L-LOWER,credit_note,ES-A,2026-03-11,50.00,EUR,Proveedor A,OPS,sepa_batch\n"
        "L-BAD-DOC,GARBAGE_TYPE,ES-A,2026-03-12,-200.00,EUR,Proveedor B,OPS,BANK\n"
        "L-BAD-PAY,INVOICE,ES-A,2026-03-13,-300.00,EUR,Proveedor C,OPS,CRYPTO\n",
        encoding="utf-8",
    )
    entries, quar = ingest_ledger_file(ledger_csv)
    assert [e.entry_id for e in entries] == ["L-EMPTY", "L-LOWER"]
    assert entries[0].doc_type == "INVOICE" and entries[0].payment_method == "BANK"
    assert entries[1].doc_type == "CREDIT_NOTE" and entries[1].payment_method == "SEPA_BATCH"

    assert len(quar) == 2
    by_code = {q.reason_code: q for q in quar}
    assert set(by_code) == {"INVALID_DOC_TYPE", "INVALID_PAYMENT_METHOD"}
    assert "GARBAGE_TYPE" in by_code["INVALID_DOC_TYPE"].raw_payload_json
    assert "CRYPTO" in by_code["INVALID_PAYMENT_METHOD"].raw_payload_json

    # When optional doc_type and payment_method columns are absent entirely, defaults apply cleanly
    minimal_csv = tmp_path / "ledger_minimal.csv"
    minimal_csv.write_text(
        "entry_id,account_id,booking_date,amount,currency,vendor_name,department_id\n"
        "L-MIN,ES-A,2026-03-15,-75.00,EUR,Proveedor Min,OPS\n",
        encoding="utf-8",
    )
    min_entries, min_quar = ingest_ledger_file(minimal_csv)
    assert len(min_quar) == 0
    assert len(min_entries) == 1
    assert min_entries[0].doc_type == "INVOICE" and min_entries[0].payment_method == "BANK"

    # Excel (.xlsx) ledger: None/whitespace defaults cleanly while numeric/unknown values quarantine
    xlsx_path = tmp_path / "ledger_contract.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(
        [
            "entry_id",
            "doc_type",
            "account_id",
            "booking_date",
            "amount",
            "currency",
            "vendor_name",
            "department_id",
            "payment_method",
        ]
    )
    ws.append(["X-NONE", None, "ES-A", "2026-03-10", -100.0, "EUR", "Prov X", "OPS", None])
    ws.append(["X-NUM-DOC", 999, "ES-A", "2026-03-11", -100.0, "EUR", "Prov X", "OPS", "BANK"])
    ws.append(["X-NUM-PAY", "INVOICE", "ES-A", "2026-03-12", -100.0, "EUR", "Prov X", "OPS", 123])
    wb.save(xlsx_path)

    x_entries, x_quar = ingest_ledger_file(xlsx_path)
    assert [e.entry_id for e in x_entries] == ["X-NONE"]
    assert x_entries[0].doc_type == "INVOICE" and x_entries[0].payment_method == "BANK"
    assert [q.reason_code for q in x_quar] == ["INVALID_DOC_TYPE", "INVALID_PAYMENT_METHOD"]
