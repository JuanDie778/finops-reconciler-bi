"""Mutation selftest: disables 12 critical FinOps guards one-by-one + AST check for 0 iterrows()."""

from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from finops_reconciler_bi.controls.ledger_controls import run_ledger_controls
from finops_reconciler_bi.controls.spend_audit import run_public_spend_audit
from finops_reconciler_bi.domain.models import BudgetMonthlyRow, CanonicalBankTxn, LedgerEntry
from finops_reconciler_bi.domain.money import decimal_to_cents, quantize_cents
from finops_reconciler_bi.domain.vendor_norm import resolve_vendor_group
from finops_reconciler_bi.errors import FinOpsError
from finops_reconciler_bi.ingest.camt053 import parse_camt053_xml
from finops_reconciler_bi.ingest.norma43 import format_norma43_statement, parse_norma43_text
from finops_reconciler_bi.ingest.sign_detector import deduplicate_bank_transactions
from finops_reconciler_bi.ingest.tabular_contract import (
    ingest_bank_tabular_rows,
    ingest_public_payments,
)
from finops_reconciler_bi.reconcile.matcher import reconcile_ledger_and_bank
from finops_reconciler_bi.warehouse.case_workflow import CaseWorkflowService
from finops_reconciler_bi.warehouse.semantic_layer import get_budget_vs_actual
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse

SRC_ROOT = Path(__file__).resolve().parents[1]


def check_zero_iterrows_ast(src_root: Path | None = None) -> dict[str, Any]:
    """Scan every Python module under src/ with AST to guarantee zero .iterrows() calls."""
    root = src_root or SRC_ROOT
    violations: list[dict[str, Any]] = []
    files_scanned = 0

    for py_file in sorted(root.rglob("*.py")):
        files_scanned += 1
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "iterrows"
            ):
                violations.append(
                    {
                        "file": str(py_file.relative_to(root)),
                        "line": node.lineno,
                    }
                )

    return {
        "files_scanned": files_scanned,
        "iterrows_violations": violations,
        "passed": len(violations) == 0,
    }


def _probe_norma43_checksum(enabled: bool) -> int:
    leaks = 0
    n43 = format_norma43_statement(
        entity="0049",
        branch="1234",
        account_number="0001234567",
        owner_name="MUTATION TEST",
        statement_from=date(2026, 3, 1),
        statement_to=date(2026, 3, 31),
        opening_balance=Decimal("5000.00"),
        movements=[
            {
                "booking_date": date(2026, 3, 5),
                "amount": Decimal("-200.00"),
                "bank_ref": "M1",
                "counterparty": "PROV",
                "concept": "TEST",
            }
        ],
        corrupt_closing_cents_delta=5000,
    )
    try:
        parse_norma43_text(n43, source_file="mut.n43", verify_checksum=enabled)
        leaks += 1  # Leaked corrupt Norma 43 statement!
    except FinOpsError:
        pass

    camt_bad = """<?xml version="1.0" encoding="UTF-8"?>
    <Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">
      <BkToCstmrStmt><Stmt>
        <Acct><Id><IBAN>ES9121000418450200051332</IBAN></Id><Ccy>EUR</Ccy></Acct>
        <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">1000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-01</Dt></Dt></Bal>
        <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">999.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-31</Dt></Dt></Bal>
        <Ntry><Amt Ccy="EUR">100.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><BookgDt><Dt>2026-03-10</Dt></BookgDt></Ntry>
      </Stmt></BkToCstmrStmt>
    </Document>"""
    try:
        parse_camt053_xml(camt_bad, source_file="mut.xml", verify_balance=enabled)
        leaks += 1  # Leaked corrupt CAMT.053 statement!
    except FinOpsError:
        pass

    return leaks


def _probe_header_contract(enabled: bool) -> int:
    headers = ["account_id", "Value_Date", "amount", "currency", "counterparty", "bank_ref"]
    rows = [
        {
            "account_id": "A1",
            "Value_Date": "2026-03-10",
            "amount": "-100.00",
            "currency": "EUR",
            "counterparty": "X",
            "bank_ref": "R1",
        }
    ]
    try:
        ingest_bank_tabular_rows(headers, rows, source_file="drift.csv", enforce_contract=enabled)
        return 1  # Leaked header drift without FOP-SCHEMA-001!
    except FinOpsError:
        return 0


def _probe_strict_quarantine(enabled: bool) -> int:
    headers = ["account_id", "booking_timestamp", "amount", "currency", "counterparty", "bank_ref"]
    rows = [
        {
            "account_id": "A1",
            "booking_timestamp": "2026-03-10",
            "amount": "1.250,00 (pte)",
            "currency": "EUR",
            "counterparty": "X",
            "bank_ref": "R1",
        }
    ]
    txns, quar = ingest_bank_tabular_rows(
        headers, rows, source_file="q.csv", strict_quarantine=enabled
    )
    return 0 if (len(txns) == 0 and len(quar) == 1) else 1


def _probe_sign_aware(enabled: bool) -> int:
    vk, vg, _ = resolve_vendor_group("PROV X")
    led = LedgerEntry(
        entry_id="L1",
        doc_type="INVOICE",
        account_id="A1",
        booking_date=date(2026, 3, 10),
        amount=Decimal("-500.00"),
        amount_cents=-50000,
        currency="EUR",
        payment_ref="R1",
        vendor_raw="PROV X",
        vendor_key=vk,
        vendor_group=vg,
    )
    bk = CanonicalBankTxn(
        txn_id="B1",
        dedup_key="dk1",
        account_id="A1",
        booking_date=date(2026, 3, 10),
        amount=Decimal("500.00"),
        amount_cents=50000,
        currency="EUR",
        direction="CREDIT",
        bank_ref="R1",
        counterparty_raw="PROV X",
        vendor_key=vk,
        vendor_group=vg,
        source_format="csv",
    )
    _, _, bridges = reconcile_ledger_and_bank([led], [bk], sign_aware=enabled)
    return 0 if bridges[0].status == "AMOUNT_MISMATCH" else 1


def _probe_utc_to_madrid(enabled: bool) -> int:
    headers = ["account_id", "booking_timestamp", "amount", "currency", "counterparty", "bank_ref"]
    rows = [
        {
            "account_id": "A1",
            "booking_timestamp": "2026-03-31T22:30:00Z",
            "amount": "-1200.00",
            "currency": "EUR",
            "counterparty": "GCP",
            "bank_ref": "TZ1",
        }
    ]
    txns, _ = ingest_bank_tabular_rows(
        headers,
        rows,
        source_file="tz.csv",
        local_timezone="Europe/Madrid",
        convert_utc_to_local=enabled,
    )
    return 0 if txns[0].period_ym == "2026-04" else 1


def _probe_internal_transfers(enabled: bool) -> int:
    t1 = CanonicalBankTxn(
        txn_id="T1",
        dedup_key="d1",
        account_id="ES-A",
        booking_date=date(2026, 3, 10),
        amount=Decimal("-10000.00"),
        amount_cents=-1000000,
        currency="EUR",
        direction="DEBIT",
        bank_ref="TRF",
        counterparty_raw="CUENTA B",
        vendor_key="CUENTA B",
        vendor_group="CUENTA B",
        source_format="csv",
    )
    t2 = CanonicalBankTxn(
        txn_id="T2",
        dedup_key="d2",
        account_id="ES-B",
        booking_date=date(2026, 3, 11),
        amount=Decimal("10000.00"),
        amount_cents=1000000,
        currency="EUR",
        direction="CREDIT",
        bank_ref="TRF",
        counterparty_raw="CUENTA A",
        vendor_key="CUENTA A",
        vendor_group="CUENTA A",
        source_format="csv",
    )
    _, _, bridges = reconcile_ledger_and_bank([], [t1, t2], exclude_internal_transfers=enabled)
    return 0 if (len(bridges) == 1 and bridges[0].status == "INTERNAL_TRANSFER") else 1


def _probe_overlap_dedup(enabled: bool) -> int:
    t1 = CanonicalBankTxn(
        txn_id="B1",
        dedup_key="",
        account_id="ES-A",
        booking_date=date(2026, 3, 15),
        amount=Decimal("-500.00"),
        amount_cents=-50000,
        currency="EUR",
        direction="DEBIT",
        bank_ref="REF1",
        counterparty_raw="MSFT",
        vendor_key="MSFT",
        vendor_group="MICROSOFT IRELAND",
        source_format="csv",
    )
    t1_dup = t1.model_copy(update={"txn_id": "B1-DUP"})
    unique, _ = deduplicate_bank_transactions([[t1], [t1_dup]], enable_overlap_dedup=enabled)
    return 0 if len(unique) == 1 else 1


def _probe_decimal_po_boundary(enabled: bool) -> int:
    led = LedgerEntry(
        entry_id="PO1",
        doc_type="INVOICE",
        account_id="ES-A",
        booking_date=date(2026, 3, 5),
        amount=Decimal("-1001.00"),
        amount_cents=-100100,
        currency="EUR",
        po_number="PO-1",
        po_amount=Decimal("1000.00"),
        vendor_raw="PROV",
        vendor_key="PROV",
        vendor_group="PROV",
    )
    findings = run_ledger_controls(
        [led], po_tolerance_pct=Decimal("0.001"), use_decimal_po_tolerance=enabled
    )
    c3 = [f for f in findings if f.rule_id == "C3_INVOICE_EXCEEDS_PO"]
    return 0 if len(c3) == 0 else 1


def _probe_anti_fanout(enabled: bool) -> int:
    wh = StarWarehouse(":memory:")
    try:
        wh.upsert_budgets(
            [
                BudgetMonthlyRow(
                    year_month="2026-03",
                    department_id="OPS",
                    department_name="Operaciones",
                    budget_amount=Decimal("10000.00"),
                    budget_cents=1000000,
                    currency="EUR",
                )
            ]
        )
        entries = [
            LedgerEntry(
                entry_id=f"E{i}",
                doc_type="INVOICE",
                account_id="ES-A",
                booking_date=date(2026, 3, i + 1),
                amount=Decimal("-250.00"),
                amount_cents=-25000,
                currency="EUR",
                vendor_raw=f"V{i}",
                vendor_key=f"V{i}",
                vendor_group=f"V{i}",
                department_id="OPS",
                department_name="Operaciones",
            )
            for i in range(5)
        ]
        wh.upsert_ledger_entries(entries)
        res = get_budget_vs_actual(wh, year_month="2026-03", anti_fanout=enabled)
        return 0 if res["total_budget"] == "10000.00" else 1
    finally:
        wh.close()


def _probe_sentinel_sa6(enabled: bool) -> int:
    raw = [
        {
            "payment_id": "P1",
            "voucher_number": "V1",
            "amount": "99999999.00",
            "check_date": "03/18/2025",
            "department_name": "",
            "contract_number": "DV",
            "vendor_name": "COOK COUNTY TREASURER",
        },
        {
            "payment_id": "P2",
            "voucher_number": "V2",
            "amount": "1500.00",
            "check_date": "03/19/2025",
            "department_name": "OPS",
            "contract_number": "C1",
            "vendor_name": "VENDOR A",
        },
    ]
    rows, q = ingest_public_payments(raw, source_file="sa6.csv")
    summary = run_public_spend_audit(rows, q, filter_sentinel_sa6=enabled)
    return 0 if summary.total_valid_spend == Decimal("1500.00") else 1


def _probe_period_close_immutability(enabled: bool) -> int:
    wh = StarWarehouse(":memory:")
    try:
        e1 = LedgerEntry(
            entry_id="CL1",
            doc_type="INVOICE",
            account_id="ES-A",
            booking_date=date(2026, 3, 10),
            amount=quantize_cents("-500.00"),
            amount_cents=decimal_to_cents("-500.00"),
            currency="EUR",
            vendor_raw="V1",
            vendor_key="V1",
            vendor_group="V1",
        )
        e2 = e1.model_copy(update={"entry_id": "CL2", "booking_date": date(2026, 3, 25)})
        wh.upsert_ledger_entries([e1])
        wh.close_period("2026-03", closed_by="controller")
        try:
            wh.upsert_ledger_entries([e2], enforce_close_lock=enabled)
            return 1  # Leaked post-close mutation!
        except FinOpsError:
            return 0
    finally:
        wh.close()


def _probe_sod_guard(enabled: bool) -> int:
    wh = StarWarehouse(":memory:")
    try:
        svc = CaseWorkflowService(wh)
        c = svc.create_case(
            case_id="c-mut",
            source_ref_id="br-1",
            case_type="RECON:WRONG_PAYEE",
            severity="HIGH",
            amount=Decimal("1000.00"),
            currency="EUR",
            vendor_key="V1",
            summary="SoD probe",
        )
        svc.transition_case(c.case_id, to_status="pending_approval", actor="ana", expected_version=1)
        try:
            svc.transition_case(
                c.case_id,
                to_status="resolved",
                actor="ana",
                expected_version=2,
                enforce_sod=enabled,
            )
            return 1  # Self-approval leaked!
        except FinOpsError:
            return 0
    finally:
        wh.close()


MUTATION_PROBES: list[tuple[str, Any]] = [
    ("norma43_camt_checksum", _probe_norma43_checksum),
    ("csv_schema_header_contract", _probe_header_contract),
    ("strict_quarantine_no_silent_drop", _probe_strict_quarantine),
    ("sign_aware_matching", _probe_sign_aware),
    ("timezone_utc_to_madrid", _probe_utc_to_madrid),
    ("exclude_internal_transfers", _probe_internal_transfers),
    ("overlap_bank_deduplication", _probe_overlap_dedup),
    ("decimal_po_boundary_tolerance", _probe_decimal_po_boundary),
    ("anti_fanout_monthly_budget_join", _probe_anti_fanout),
    ("filter_sentinel_sa6", _probe_sentinel_sa6),
    ("period_close_immutability", _probe_period_close_immutability),
    ("segregation_of_duties_sod", _probe_sod_guard),
]


def run_selftest() -> dict[str, Any]:
    """Run all 12 guard mutation probes + AST check for 0 .iterrows() calls in src/."""
    results: list[dict[str, Any]] = []
    baseline_leaks_total = 0
    mutants_killed = 0

    for guard_name, probe_fn in MUTATION_PROBES:
        baseline_leaks = int(probe_fn(True))
        mutant_leaks = int(probe_fn(False))
        killed = baseline_leaks == 0 and mutant_leaks > 0
        baseline_leaks_total += baseline_leaks
        if killed:
            mutants_killed += 1
        results.append(
            {
                "guard": guard_name,
                "baseline_leaks": baseline_leaks,
                "mutant_leaks": mutant_leaks,
                "killed": killed,
            }
        )

    ast_check = check_zero_iterrows_ast()
    all_passed = (
        baseline_leaks_total == 0
        and mutants_killed == len(MUTATION_PROBES)
        and ast_check["passed"]
    )
    return {
        "passed": all_passed,
        "total_guards": len(MUTATION_PROBES),
        "baseline_leaks_total": baseline_leaks_total,
        "mutants_killed": mutants_killed,
        "ast_iterrows_check": ast_check,
        "guards": results,
    }
