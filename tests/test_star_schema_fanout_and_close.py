"""Tests for Star Schema, anti-fan-out SQL/Parquet/DuckDB parity, NO_DATA != 0.00, period close, and reports."""

from __future__ import annotations

import importlib.resources
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

from finops_reconciler_bi.cli import run_end_to_end_pipeline
from finops_reconciler_bi.domain.models import (
    BudgetMonthlyRow,
    CanonicalBankTxn,
    LedgerEntry,
    ReconBridge,
)
from finops_reconciler_bi.domain.money import decimal_to_cents
from finops_reconciler_bi.errors import FinOpsError
from finops_reconciler_bi.warehouse import star_builder
from finops_reconciler_bi.warehouse.semantic_layer import (
    get_budget_vs_actual,
    get_cash_bridge,
    get_executive_kpis,
    verify_duckdb_parquet_parity,
)
from finops_reconciler_bi.warehouse.star_builder import (
    PACKAGED_SQL_PACKAGE,
    STAR_EXPORT_TABLES,
    StarWarehouse,
    _load_sql_script,
)

ROOT_DIR = Path(__file__).resolve().parents[1]
FIXTURES_SUITE = Path(__file__).resolve().parent / "fixtures" / "spanish_bank_suite"


def test_anti_fanout_full_outer_and_no_data_rule(tmp_path: Path) -> None:
    wh = StarWarehouse(tmp_path / "star.sqlite")
    try:
        # Empty period -> explicit NO_DATA (never 0.00 EUR)
        empty_kpi = get_executive_kpis(wh, period_ym="2025-01")
        assert empty_kpi["status"] == "NO_DATA"
        assert empty_kpi["value"] is None
        empty_bva = get_budget_vs_actual(wh, year_month="2025-01")
        assert empty_bva["status"] == "NO_DATA"
        assert empty_bva["value"] is None

        # Monthly budgets for OPS (12,000) and MKT (4,000, zero actuals)
        wh.upsert_budgets(
            [
                BudgetMonthlyRow(
                    year_month="2026-03",
                    department_id="OPS",
                    department_name="Operaciones",
                    budget_amount=Decimal("12000.00"),
                    budget_cents=1200000,
                    currency="EUR",
                ),
                BudgetMonthlyRow(
                    year_month="2026-03",
                    department_id="MKT",
                    department_name="Marketing",
                    budget_amount=Decimal("4000.00"),
                    budget_cents=400000,
                    currency="EUR",
                ),
            ]
        )
        # 10 daily entries in OPS + 1 in unbudgeted RND + 1 internal transfer (excluded) + 1 sentinel (excluded)
        entries = [
            LedgerEntry(
                entry_id=f"OPS-{i:02d}",
                doc_type="INVOICE",
                account_id="ES-A",
                booking_date=date(2026, 3, i + 1),
                amount=Decimal("-500.00"),
                amount_cents=-50000,
                currency="EUR",
                vendor_raw=f"Prov {i}",
                vendor_key=f"PROV {i}",
                vendor_group=f"PROV {i}",
                department_id="OPS",
                department_name="Operaciones",
            )
            for i in range(10)
        ]
        entries.extend(
            [
                LedgerEntry(
                    entry_id="RND-01",
                    doc_type="EXPENSE",
                    account_id="ES-A",
                    booking_date=date(2026, 3, 15),
                    amount=Decimal("-300.00"),
                    amount_cents=-30000,
                    currency="EUR",
                    vendor_raw="Lab RND",
                    vendor_key="LAB RND",
                    vendor_group="LAB RND",
                    department_id="RND",
                    department_name="I+D",
                ),
                LedgerEntry(
                    entry_id="TRF-EXCL",
                    doc_type="INVOICE",
                    account_id="ES-A",
                    booking_date=date(2026, 3, 16),
                    amount=Decimal("-9000.00"),
                    amount_cents=-900000,
                    currency="EUR",
                    vendor_raw="Traspaso",
                    vendor_key="TRASPASO",
                    vendor_group="TRASPASO",
                    department_id="OPS",
                    department_name="Operaciones",
                    classification="INTERNAL_TRANSFER",
                ),
                LedgerEntry(
                    entry_id="SENT-EXCL",
                    doc_type="INVOICE",
                    account_id="ES-A",
                    booking_date=date(2026, 3, 17),
                    amount=Decimal("-99999999.00"),
                    amount_cents=-9999999900,
                    currency="EUR",
                    vendor_raw="Sentinel",
                    vendor_key="SENTINEL",
                    vendor_group="SENTINEL",
                    department_id="OPS",
                    department_name="Operaciones",
                    is_sentinel=True,
                ),
            ]
        )
        wh.upsert_ledger_entries(entries)

        bva = get_budget_vs_actual(wh, year_month="2026-03", anti_fanout=True)
        assert bva["status"] == "OK"
        # Total budget MUST be 16,000.00 (12,000 OPS + 4,000 MKT), NEVER multiplied by 10!
        assert bva["total_budget"] == "16000.00"
        # Actual MUST be 5,300.00 (5,000 OPS + 300 RND), excluding transfer and sentinel
        assert bva["total_actual"] == "5300.00"
        by_dept = {r["department_id"]: r for r in bva["rows"]}
        assert by_dept["OPS"]["budget_amount"] == "12000.00"
        assert by_dept["OPS"]["tx_count"] == 10
        assert by_dept["MKT"]["has_actuals"] is False and by_dept["MKT"]["budget_amount"] == "4000.00"
        assert by_dept["RND"]["has_budget"] is False and by_dept["RND"]["actual_spend"] == "300.00"

        # Export Parquet and verify DuckDB parity
        pq_dir = tmp_path / "parquet"
        pq_res = wh.export_to_parquet(pq_dir)
        assert pq_res["counts_match"] is True
        parity = verify_duckdb_parquet_parity(wh, pq_dir)
        assert parity["parity_ok"] is True
        assert parity["duckdb_parquet"]["total_budget"] == "16000.00"
        assert parity["duckdb_parquet"]["total_actual"] == "5300.00"

        # Multi-currency & PAYMENT doc_type anti-fan-out check:
        # Adding a USD invoice + EUR PAYMENT in OPS must NOT double EUR budget or double-count spend!
        wh.upsert_ledger_entries(
            [
                LedgerEntry(
                    entry_id="PAY-NO-DBL",
                    doc_type="PAYMENT",
                    account_id="ES-A",
                    booking_date=date(2026, 3, 20),
                    amount=Decimal("-500.00"),
                    amount_cents=-50000,
                    currency="EUR",
                    vendor_raw="Prov 1",
                    vendor_key="PROV 1",
                    vendor_group="PROV 1",
                    department_id="OPS",
                    department_name="Operaciones",
                ),
                LedgerEntry(
                    entry_id="OPS-USD-1",
                    doc_type="INVOICE",
                    account_id="ES-A",
                    booking_date=date(2026, 3, 21),
                    amount=Decimal("-200.00"),
                    amount_cents=-20000,
                    currency="USD",
                    vendor_raw="US Cloud",
                    vendor_key="US CLOUD",
                    vendor_group="US CLOUD",
                    department_id="OPS",
                    department_name="Operaciones",
                ),
            ]
        )
        # WRONG_PAYEE bridge must contribute full bank exposure (890.00 EUR), never 0.00!
        wh.replace_reconciliation_bridges(
            [
                ReconBridge(
                    bridge_id="br-wp",
                    status="WRONG_PAYEE",
                    ledger_entry_ids=["OPS-01"],
                    bank_txn_ids=["BK-WP"],
                    ledger_amount=Decimal("-890.00"),
                    bank_amount=Decimal("-890.00"),
                    delta_amount=Decimal("0.00"),
                    currency="EUR",
                    period_ym="2026-03",
                    rule_applied="step1_ref_wrong_payee",
                    notes="Wrong payee exposure test",
                )
            ]
        )
        bva_mc = get_budget_vs_actual(wh, year_month="2026-03")
        assert bva_mc["total_budget"] == "16000.00"  # ZERO multi-currency fan-out!
        assert bva_mc["total_actual"] == "5500.00"  # 5300 EUR + 200 USD, PAYMENT excluded
        usd_row = next(r for r in bva_mc["rows"] if r["currency"] == "USD")
        assert usd_row["budget_amount"] == "0.00" and usd_row["actual_spend"] == "200.00"
        kpi_mc = get_executive_kpis(wh, period_ym="2026-03")
        assert kpi_mc["periods"][0]["operating_ledger_spend"] == "5500.00"
        assert kpi_mc["periods"][0]["break_exposure"] == "890.00"

        # Verify month_start_date links cleanly to dim_date for Power BI 1:N relationships
        msd = wh.conn.execute(
            """
            SELECT COUNT(*) FROM fact_budget_monthly b
            INNER JOIN dim_date d ON b.month_start_date = d.date_key
            """
        ).fetchone()[0]
        assert msd == 2

        wh.export_to_parquet(pq_dir)
        assert verify_duckdb_parquet_parity(wh, pq_dir)["parity_ok"] is True
    finally:
        wh.close()


def test_period_close_sha256_and_post_close_mutation_block() -> None:
    wh = StarWarehouse(":memory:")
    try:
        e1 = LedgerEntry(
            entry_id="M1",
            doc_type="INVOICE",
            account_id="ES-A",
            booking_date=date(2026, 3, 10),
            amount=Decimal("-400.00"),
            amount_cents=decimal_to_cents("-400.00"),
            currency="EUR",
            vendor_raw="Prov 1",
            vendor_key="PROV 1",
            vendor_group="PROV 1",
        )
        wh.upsert_ledger_entries([e1])
        rec = wh.close_period("2026-03", closed_by="cfo")
        assert len(rec.fingerprint_sha256) == 64

        integrity = wh.verify_period_close_integrity("2026-03")
        assert integrity["integrity_valid"] is True

        # Double close blocked
        with pytest.raises(FinOpsError) as exc_dup:
            wh.close_period("2026-03", closed_by="cfo")
        assert exc_dup.value.detail.code == "FOP-CLOSE-409"

        # Retroactive ledger write blocked
        with pytest.raises(FinOpsError) as exc_led:
            wh.upsert_ledger_entries([e1.model_copy(update={"entry_id": "M2-BACKDATE"})])
        assert exc_led.value.detail.code == "FOP-CLOSE-409"

        # Retroactive bank write blocked
        late_bank = CanonicalBankTxn(
            txn_id="B-BACK",
            dedup_key="dk-back",
            account_id="ES-A",
            booking_date=date(2026, 3, 25),
            amount=Decimal("-100.00"),
            amount_cents=-10000,
            currency="EUR",
            direction="DEBIT",
            vendor_key="X",
            vendor_group="X",
            source_format="csv",
        )
        with pytest.raises(FinOpsError) as exc_bk:
            wh.upsert_bank_movements([late_bank])
        assert exc_bk.value.detail.code == "FOP-CLOSE-409"

        # Retroactive budget write on closed period also blocked with FOP-CLOSE-409
        with pytest.raises(FinOpsError) as exc_bud:
            wh.upsert_budgets(
                [
                    BudgetMonthlyRow(
                        year_month="2026-03",
                        department_id="OPS",
                        department_name="Operaciones",
                        budget_amount=Decimal("99999.00"),
                        budget_cents=9999900,
                        currency="EUR",
                    )
                ]
            )
        assert exc_bud.value.detail.code == "FOP-CLOSE-409"

        # Next open period (2026-04) remains writable!
        e_apr = e1.model_copy(update={"entry_id": "M-APR", "booking_date": date(2026, 4, 2)})
        assert wh.upsert_ledger_entries([e_apr]) == 1
    finally:
        wh.close()


def test_offline_full_pipeline_exports_7_excel_sheets_and_memo(tmp_path: Path) -> None:
    db_path = tmp_path / "star.sqlite"
    pq_dir = tmp_path / "parquet"
    xlsx_path = tmp_path / "report.xlsx"
    memo_path = tmp_path / "memo.md"

    result = run_end_to_end_pipeline(
        suite_dir=FIXTURES_SUITE,
        db_path=db_path,
        parquet_dir=pq_dir,
        xlsx_path=xlsx_path,
        memo_path=memo_path,
        reset_db=True,
        include_public_audit=True,
    )
    assert result["duckdb_parity"]["parity_ok"] is True
    assert result["parquet_export"]["counts_match"] is True
    assert result["overlap_duplicates_skipped"] == 2
    assert xlsx_path.exists() and memo_path.exists()

    # Verify all 7 sheets exist, numeric cells are true Excel numbers (not text), and Cash Bridge == 0.00
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    assert wb.sheetnames == [
        "Resumen_KPIs",
        "Puente_Conciliacion",
        "Casos_Excepcion_SoD",
        "Presupuesto_vs_Real",
        "Spend_Audit_Chicago_Real",
        "Cuarentena_Datos",
        "Cierre_Mensual",
    ]
    ws_bva = wb["Presupuesto_vs_Real"]
    bva_row2 = list(ws_bva.iter_rows(min_row=2, max_row=2, values_only=True))[0]
    assert isinstance(bva_row2[4], (int, float))  # Excel numeric budget_amount (no "Number Stored as Text")
    assert isinstance(bva_row2[5], (int, float))  # Excel numeric actual_spend
    wb.close()

    wh = StarWarehouse(db_path)
    try:
        bridge = get_cash_bridge(wh)
        assert all(row["balance_diff"] == "0.00" for row in bridge)
    finally:
        wh.close()

    memo_text = memo_path.read_text(encoding="utf-8")
    assert "VERIFICADA AL CENTIMO" in memo_text
    assert "Potential Duplicate Recovery" not in memo_text or "$" not in memo_text
    assert "$" not in memo_text


def test_packaged_sql_resources_match_root_and_load_without_repo_sql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sql_root = ROOT_DIR / "sql"
    for filename in ("star_schema.sql", "semantic_views.sql"):
        root_bytes = (sql_root / filename).read_bytes()
        pkg_resource = importlib.resources.files(PACKAGED_SQL_PACKAGE).joinpath("sql", filename)
        assert pkg_resource.is_file()
        assert pkg_resource.read_bytes() == root_bytes

    # Simulate non-editable wheel install where repo root sql/ does not exist
    monkeypatch.setattr(star_builder, "_SQL_DIR", tmp_path / "nonexistent_sql_dir")
    wh = StarWarehouse(":memory:")
    try:
        tables = {
            row[0]
            for row in wh.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        views = {
            row[0]
            for row in wh.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'view'"
            ).fetchall()
        }
        for required_table in (*STAR_EXPORT_TABLES, "exception_cases", "case_events"):
            assert required_table in tables
        assert {
            "v_executive_kpis",
            "v_budget_vs_actual_monthly",
            "v_cash_bridge",
            "v_open_exceptions_queue",
            "v_spend_audit_summary",
        } <= views
        assert get_executive_kpis(wh)["status"] == "NO_DATA"
    finally:
        wh.close()

    # Verify fallback to _SQL_DIR and explicit FileNotFoundError when neither exists
    monkeypatch.setattr(star_builder, "_SQL_DIR", sql_root)
    monkeypatch.setattr(star_builder, "PACKAGED_SQL_PACKAGE", "nonexistent_pkg_xyz")
    assert "CREATE TABLE" in _load_sql_script("star_schema.sql")

    monkeypatch.setattr(star_builder, "_SQL_DIR", tmp_path / "also_missing")
    with pytest.raises(FileNotFoundError):
        _load_sql_script("star_schema.sql")
