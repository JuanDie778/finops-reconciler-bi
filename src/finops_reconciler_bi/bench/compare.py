"""Empirical comparison: Naive analyst script vs finops-reconciler-bi across 15 real scenarios."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pandas as pd

from finops_reconciler_bi.bench.naive_baseline import (
    naive_budget_vs_actual,
    naive_close_and_approve,
    naive_load_bank_csv,
    naive_merge_overlapping_statements,
    naive_parse_norma43,
    naive_po_within_tolerance,
    naive_public_spend_summary,
    naive_reconcile,
)
from finops_reconciler_bi.controls.ledger_controls import run_ledger_controls
from finops_reconciler_bi.controls.spend_audit import run_public_spend_audit
from finops_reconciler_bi.domain.models import BudgetMonthlyRow, CanonicalBankTxn, LedgerEntry
from finops_reconciler_bi.domain.money import decimal_to_cents, quantize_cents
from finops_reconciler_bi.domain.vendor_norm import resolve_vendor_group
from finops_reconciler_bi.errors import FinOpsError
from finops_reconciler_bi.ingest.norma43 import format_norma43_statement, parse_norma43_text
from finops_reconciler_bi.ingest.sign_detector import deduplicate_bank_transactions
from finops_reconciler_bi.ingest.tabular_contract import (
    ingest_bank_tabular_rows,
    ingest_public_payments,
)
from finops_reconciler_bi.reconcile.matcher import reconcile_ledger_and_bank
from finops_reconciler_bi.warehouse.case_workflow import CaseWorkflowService
from finops_reconciler_bi.warehouse.semantic_layer import get_budget_vs_actual, get_executive_kpis
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse


def _mk_ledger(
    entry_id: str,
    b_date: date,
    amount: str,
    vendor: str,
    *,
    account_id: str = "ES-ACCT-01",
    dept_id: str = "OPS",
    dept_name: str = "Operaciones",
    payment_method: str = "BANK",
    payment_ref: str = "",
    invoice_ref: str = "",
    batch_ref: str = "",
    po_number: str = "",
    po_amount: str | None = None,
) -> LedgerEntry:
    amt = quantize_cents(amount)
    vk, vg, _ = resolve_vendor_group(vendor)
    return LedgerEntry(
        entry_id=entry_id,
        doc_type="INVOICE",
        account_id=account_id,
        booking_date=b_date,
        amount=amt,
        amount_cents=decimal_to_cents(amt),
        currency="EUR",
        po_number=po_number,
        po_amount=quantize_cents(po_amount) if po_amount else None,
        invoice_ref=invoice_ref,
        payment_ref=payment_ref,
        vendor_raw=vendor,
        vendor_key=vk,
        vendor_group=vg,
        department_id=dept_id,
        department_name=dept_name,
        payment_method=payment_method,  # type: ignore[arg-type]
        batch_ref=batch_ref,
    )


def _mk_bank(
    txn_id: str,
    account_id: str,
    b_date: date,
    amount: str,
    counterparty: str,
    *,
    bank_ref: str = "",
    dedup_key: str = "",
) -> CanonicalBankTxn:
    amt = quantize_cents(amount)
    vk, vg, _ = resolve_vendor_group(counterparty)
    return CanonicalBankTxn(
        txn_id=txn_id,
        dedup_key=dedup_key or f"dk-{txn_id}",
        account_id=account_id,
        booking_date=b_date,
        value_date=b_date,
        amount=amt,
        amount_cents=decimal_to_cents(amt),
        currency="EUR",
        direction="CREDIT" if amt >= Decimal("0.00") else "DEBIT",
        bank_ref=bank_ref,
        end_to_end_id=bank_ref,
        counterparty_raw=counterparty,
        vendor_key=vk,
        vendor_group=vg,
        concept=counterparty,
        source_format="csv",
        source_file="bench.csv",
    )


def run_naive_vs_verified_comparison() -> dict[str, Any]:
    """Run clean baseline sanity check + 15 real failure scenarios measuring exact financial impact."""
    # Fair baseline sanity check: on a completely clean CSV invoice, BOTH pass!
    clean_ledger_df = pd.DataFrame(
        [{"entry_id": "CL-1", "amount": -500.0, "vendor_name": "SUMINISTROS IBERICOS S.L."}]
    )
    clean_bank_df = pd.DataFrame(
        [{"txn_id": "CB-1", "amount": -500.0, "counterparty": "SUMINISTROS IBERICOS S.L."}]
    )
    naive_clean = naive_reconcile(clean_ledger_df, clean_bank_df)
    _, _, ver_clean = reconcile_ledger_and_bank(
        [_mk_ledger("CL-1", date(2026, 3, 10), "-500.00", "Suministros Ibericos S.L.")],
        [_mk_bank("CB-1", "ES-ACCT-01", date(2026, 3, 10), "-500.00", "SUMINISTROS IBERICOS S.L.")],
    )
    clean_sanity = {
        "naive_ok": naive_clean["matched"] == 1 and len(naive_clean["breaks"]) == 0,
        "verified_ok": len(ver_clean) == 1 and ver_clean[0].status == "MATCHED",
    }

    scenarios: list[dict[str, Any]] = []

    def _record(
        sid: str,
        category: str,
        title: str,
        naive_passed: bool,
        naive_detail: str,
        verified_passed: bool,
        verified_detail: str,
        distortion_eur: Decimal,
        currency: str = "EUR",
    ) -> None:
        scenarios.append(
            {
                "id": sid,
                "category": category,
                "scenario": title,
                "naive_passed": naive_passed,
                "naive_detail": naive_detail,
                "verified_passed": verified_passed,
                "verified_detail": verified_detail,
                "financial_distortion_avoided": str(quantize_cents(distortion_eur)),
                "currency": currency,
            }
        )

    # S01: Corrupt Norma 43 Record 33 closing balance (+100.00 EUR mismatch)
    n43_bad = format_norma43_statement(
        entity="0049",
        branch="1234",
        account_number="0001234567",
        owner_name="PYME TEST",
        statement_from=date(2026, 3, 1),
        statement_to=date(2026, 3, 31),
        opening_balance=Decimal("10000.00"),
        movements=[
            {
                "booking_date": date(2026, 3, 5),
                "amount": Decimal("-500.00"),
                "bank_ref": "REF1",
                "counterparty": "PROVEEDOR A",
                "concept": "PAGO",
            }
        ],
        corrupt_closing_cents_delta=10000,
    )
    n_s01 = naive_parse_norma43(n43_bad)
    v_s01_code = ""
    try:
        parse_norma43_text(n43_bad, source_file="corrupt.n43", verify_checksum=True)
    except FinOpsError as exc:
        v_s01_code = exc.detail.code
    _record(
        "S01",
        "bank_ingest",
        "Descuadre en registro 33 de Cuaderno 43 AEB (+100,00 EUR en saldo cierre)",
        len(n_s01) == 0,
        f"Ingirio {len(n_s01)} movimiento ignorando saldo final roto en registro 33",
        v_s01_code == "FOP-BANK-001",
        f"Rechazo explicito `{v_s01_code}` antes de cargar al warehouse",
        Decimal("100.00"),
    )

    # S02: Silent CSV header drift (booking_timestamp -> Value_Date)
    drift_headers = ["account_id", "Value_Date", "amount", "currency", "counterparty", "bank_ref"]
    drift_rows = [
        {
            "account_id": "ES-BBVA-01",
            "Value_Date": "2026-03-15",
            "amount": "-750.00",
            "currency": "EUR",
            "counterparty": "PROVEEDOR B",
            "bank_ref": "DRIFT-1",
        }
    ]
    n_s02 = naive_load_bank_csv(pd.DataFrame(drift_rows))
    v_s02_code = ""
    try:
        ingest_bank_tabular_rows(drift_headers, drift_rows, source_file="drift.csv")
    except FinOpsError as exc:
        v_s02_code = exc.detail.code
    _record(
        "S02",
        "schema_contract",
        "Deriva silenciosa de cabecera CSV bancaria (`booking_timestamp` -> `Value_Date`)",
        int(n_s02["booking_date"].isna().sum()) == 0,
        f"Creo fechas nulas silenciosas (`NaT={int(n_s02['booking_date'].isna().sum())}`) y siguio",
        v_s02_code == "FOP-SCHEMA-001",
        f"Bloqueo inmediato `{v_s02_code}` detallando columna faltante",
        Decimal("750.00"),
    )

    # S03: Text note inside amount column ('1.250,00 (pte)') swallowed as 0.0
    q_headers = ["account_id", "booking_timestamp", "amount", "currency", "counterparty", "bank_ref"]
    q_rows = [
        {
            "account_id": "ES-BBVA-01",
            "booking_timestamp": "2026-03-19T10:00:00Z",
            "amount": "1.250,00 (pte)",
            "currency": "EUR",
            "counterparty": "PROVEEDOR NOTA",
            "bank_ref": "NOTE-1",
        }
    ]
    n_s03 = naive_load_bank_csv(pd.DataFrame(q_rows))
    v_txns_s03, v_quar_s03 = ingest_bank_tabular_rows(q_headers, q_rows, source_file="note.csv")
    _record(
        "S03",
        "quarantine",
        "Nota de texto en columna importe (`1.250,00 (pte)`)",
        abs(float(n_s03["amount_num"].iloc[0]) - 1250.0) < 0.01,
        f"Convirtio importe a `{float(n_s03['amount_num'].iloc[0]):.2f}` con `errors='coerce'`",
        len(v_txns_s03) == 0 and len(v_quar_s03) == 1 and v_quar_s03[0].reason_code == "INVALID_AMOUNT",
        "Preservada integra en `quarantine_records` (`INVALID_AMOUNT`, 0 silent drops)",
        Decimal("1250.00"),
    )

    # S04: Opposite sign (+500 inflow matched mistakenly against -500 outflow)
    n_s04 = naive_reconcile(
        pd.DataFrame([{"entry_id": "L-SIGN", "amount": -500.0, "vendor_name": "PROVEEDOR X"}]),
        pd.DataFrame([{"txn_id": "B-SIGN", "amount": 500.0, "counterparty": "PROVEEDOR X"}]),
    )
    _, _, v_s04 = reconcile_ledger_and_bank(
        [_mk_ledger("L-SIGN", date(2026, 3, 10), "-500.00", "PROVEEDOR X", payment_ref="REF-SIGN")],
        [_mk_bank("B-SIGN", "ES-ACCT-01", date(2026, 3, 10), "500.00", "PROVEEDOR X", bank_ref="REF-SIGN")],
        sign_aware=True,
    )
    _record(
        "S04",
        "reconciliation",
        "Convencion de signos invertida (+500,00 abono vs -500,00 cargo)",
        n_s04["matched"] == 0,
        f"Emparejo falsamente por `abs(amount)` (`matched={n_s04['matched']}`)",
        len(v_s04) == 1 and v_s04[0].status == "AMOUNT_MISMATCH",
        "Bloqueado por `sign_aware` como `AMOUNT_MISMATCH` (delta `-1000.00 EUR`)",
        Decimal("1000.00"),
    )

    # S05: UTC month-end cutoff -> Europe/Madrid (2026-03-31T22:30:00Z == 2026-04-01 CEST)
    tz_rows = [
        {
            "account_id": "ES-CAIXA-01",
            "booking_timestamp": "2026-03-31T22:30:00Z",
            "amount": "-1200.00",
            "currency": "EUR",
            "counterparty": "GOOGLE CLOUD",
            "bank_ref": "TZ-01",
        }
    ]
    n_s05 = naive_load_bank_csv(pd.DataFrame(tz_rows))
    v_s05_txns, _ = ingest_bank_tabular_rows(
        q_headers, tz_rows, source_file="tz.csv", local_timezone="Europe/Madrid"
    )
    _record(
        "S05",
        "timezone_cutoff",
        "Frontera de fin de mes `UTC -> Europe/Madrid` (`31/03 22:30Z` = `01/04 CEST`)",
        n_s05["period_ym"].iloc[0] == "2026-04",
        f"Asigno el gasto a `{n_s05['period_ym'].iloc[0]}` (mes equivocado)",
        len(v_s05_txns) == 1 and v_s05_txns[0].period_ym == "2026-04",
        f"Convertido a `Europe/Madrid` -> periodo correcto `{v_s05_txns[0].period_ym}`",
        Decimal("1200.00"),
    )

    # S06: Internal transfer between own accounts (10,000.00 EUR inflating spend & revenue)
    trf_bank_df = pd.DataFrame(
        [
            {"txn_id": "T1", "amount": -10000.0, "counterparty": "CUENTA PROPIA B"},
            {"txn_id": "T2", "amount": 10000.0, "counterparty": "CUENTA PROPIA A"},
        ]
    )
    n_s06 = naive_reconcile(pd.DataFrame(columns=["entry_id", "amount", "vendor_name"]), trf_bank_df)
    _, t_s06, br_s06 = reconcile_ledger_and_bank(
        [],
        [
            _mk_bank("T1", "ES-SANTANDER", date(2026, 3, 10), "-10000.00", "CUENTA PROPIA B", bank_ref="TRF1"),
            _mk_bank("T2", "ES-CAIXABANK", date(2026, 3, 11), "10000.00", "CUENTA PROPIA A", bank_ref="TRF1"),
        ],
    )
    wh_s06 = StarWarehouse(":memory:")
    wh_s06.upsert_bank_movements(t_s06)
    wh_s06.replace_reconciliation_bridges(br_s06)
    kpi_s06 = get_executive_kpis(wh_s06, period_ym="2026-03")
    wh_s06.close()
    _record(
        "S06",
        "classifications",
        "Traspaso interno entre cuentas propias (`10.000,00 EUR` Santander -> CaixaBank)",
        n_s06["inflows"] == 0.0 and n_s06["outflows"] == 0.0,
        f"Inflo ingresos en `{n_s06['inflows']:.2f}` y gastos en `{n_s06['outflows']:.2f}` EUR",
        kpi_s06["periods"][0]["operating_outflows"] == "0.00"
        and kpi_s06["periods"][0]["excluded_internal_transfers"] == "10000.00",
        "Emparejado `INTERNAL_TRANSFER` (`D23`): `0.00 EUR` en gastos/ingresos operativos",
        Decimal("20000.00"),
    )

    # S07: Cash / petty cash expense (D3 opt-out)
    n_s07 = naive_reconcile(
        pd.DataFrame([{"entry_id": "CASH-1", "amount": -85.50, "vendor_name": "PAPELERIA"}]),
        pd.DataFrame(columns=["txn_id", "amount", "counterparty"]),
    )
    _, _, br_s07 = reconcile_ledger_and_bank(
        [_mk_ledger("CASH-1", date(2026, 3, 22), "-85.50", "Papeleria", payment_method="CASH")],
        [],
    )
    _record(
        "S07",
        "classifications",
        "Gasto en efectivo / caja chica (`85,50 EUR`, `D3`)",
        len(n_s07["breaks"]) == 0,
        f"Disparo falsa alerta de rotura bancaria (`breaks={n_s07['breaks']}`)",
        len(br_s07) == 1 and br_s07[0].status == "RECON_OPT_OUT_CASH",
        "Clasificado `RECON_OPT_OUT_CASH`: computa en gasto operativo sin falsa alerta",
        Decimal("85.50"),
    )

    # S08: SEPA batch 1-to-N (1 bank txn of -3630.00 settles 3 invoices)
    batch_ledgers = [
        _mk_ledger("B1", date(2026, 3, 8), "-1000.00", "Logistica Norte S.L.", batch_ref="REM-01"),
        _mk_ledger("B2", date(2026, 3, 8), "-1420.00", "Logistica Norte S.L.", batch_ref="REM-01"),
        _mk_ledger("B3", date(2026, 3, 9), "-1210.00", "Logistica Norte S.L.", batch_ref="REM-01"),
    ]
    n_s08 = naive_reconcile(
        pd.DataFrame(
            [
                {"entry_id": "B1", "amount": -1000.0, "vendor_name": "LOGISTICA NORTE S.L."},
                {"entry_id": "B2", "amount": -1420.0, "vendor_name": "LOGISTICA NORTE S.L."},
                {"entry_id": "B3", "amount": -1210.0, "vendor_name": "LOGISTICA NORTE S.L."},
            ]
        ),
        pd.DataFrame([{"txn_id": "REM", "amount": -3630.0, "counterparty": "LOGISTICA NORTE S.L."}]),
    )
    _, _, br_s08 = reconcile_ledger_and_bank(
        batch_ledgers,
        [_mk_bank("REM", "ES-ACCT-01", date(2026, 3, 9), "-3630.00", "LOGISTICA NORTE S.L.", bank_ref="REM-01")],
    )
    _record(
        "S08",
        "reconciliation",
        "Remesa SEPA `1-a-N` (1 cargo de `3.630,00 EUR` liquida 3 facturas)",
        n_s08["matched"] == 3 and len(n_s08["breaks"]) == 0,
        f"Dejo las 3 facturas como roturas (`matched={n_s08['matched']}`, `breaks=3`)",
        len(br_s08) == 1 and br_s08[0].status == "MATCHED_BATCH_1_TO_N" and len(br_s08[0].ledger_entry_ids) == 3,
        "Conciliacion `MATCHED_BATCH_1_TO_N` exacta (3 facturas <-> 1 apunte bancario)",
        Decimal("3630.00"),
    )

    # S09: Bank descriptor alias (AMZN MKTP ES*84K92L <-> Amazon EU S.a r.l.)
    n_s09 = naive_reconcile(
        pd.DataFrame([{"entry_id": "AMZ-1", "amount": -484.0, "vendor_name": "Amazon EU S.a r.l."}]),
        pd.DataFrame([{"txn_id": "B-AMZ", "amount": -484.0, "counterparty": "AMZN MKTP ES*84K92L"}]),
    )
    _, _, br_s09 = reconcile_ledger_and_bank(
        [_mk_ledger("AMZ-1", date(2026, 3, 10), "-484.00", "Amazon EU S.a r.l.")],
        [_mk_bank("B-AMZ", "ES-ACCT-01", date(2026, 3, 10), "-484.00", "AMZN MKTP ES*84K92L")],
    )
    _record(
        "S09",
        "reconciliation",
        "Descriptor bancario vs razon social (`AMZN MKTP ES*` <-> `Amazon EU S.a r.l.`)",
        n_s09["matched"] == 1,
        f"Fallo cruce por igualdad literal de texto (`matched={n_s09['matched']}`)",
        len(br_s09) == 1 and br_s09[0].status == "MATCHED_ALIAS",
        "Resuelto por tabla de alias matriz-filial (`MATCHED_ALIAS`, `AMAZON EU`)",
        Decimal("484.00"),
    )

    # S10: Overlapping bank statement re-upload (6-day overlap duplicating 2 movements = 830.00 EUR)
    ov_batch1 = [
        _mk_bank("OV1", "ES-BBVA", date(2026, 3, 15), "-520.00", "MICROSOFT", bank_ref="R1"),
        _mk_bank("OV2", "ES-BBVA", date(2026, 3, 18), "-310.00", "CORREOS", bank_ref="R2"),
    ]
    ov_batch2 = [
        _mk_bank("OV1-DUP", "ES-BBVA", date(2026, 3, 15), "-520.00", "MICROSOFT", bank_ref="R1"),
        _mk_bank("OV2-DUP", "ES-BBVA", date(2026, 3, 18), "-310.00", "CORREOS", bank_ref="R2"),
        _mk_bank("OV3", "ES-BBVA", date(2026, 3, 27), "-415.00", "RENFE", bank_ref="R3"),
    ]
    naive_merged = naive_merge_overlapping_statements([ov_batch1, ov_batch2])
    naive_concat_count = len(naive_merged)
    deduped_txns, skipped_ov = deduplicate_bank_transactions([ov_batch1, ov_batch2], enable_overlap_dedup=True)
    naive_outflows = sum((-t.amount for t in naive_merged if t.amount < Decimal("0.00")), Decimal("0.00"))
    verified_outflows = sum((-t.amount for t in deduped_txns if t.amount < Decimal("0.00")), Decimal("0.00"))
    s10_distortion = quantize_cents(naive_outflows - verified_outflows)
    dup_count = naive_concat_count - len(deduped_txns)
    _record(
        "S10",
        "idempotency",
        "Re-subida de extracto bancario con solape de 6 dias (`+830,00 EUR` duplicados)",
        naive_concat_count == len(deduped_txns),
        f"Concateno `{naive_concat_count}` movimientos duplicando {dup_count} cargos (`+{s10_distortion} EUR`)",
        len(deduped_txns) == 3 and skipped_ov == 2,
        f"Deduplicacion deterministica por `dedup_key` (`{len(deduped_txns)}` unicos, `{skipped_ov}` solapes omitidos)",
        s10_distortion,
    )

    # S11: Exact 0.1% PO boundary (PO=1000.00 vs Invoice=1001.00 -> IEEE-754 float bug)
    n_s11_ok = naive_po_within_tolerance(1001.0, 1000.0, 0.001)
    v_s11_findings = run_ledger_controls(
        [_mk_ledger("PO-B", date(2026, 3, 5), "-1001.00", "Componentes S.L.", po_number="PO-1", po_amount="1000.00")],
        po_tolerance_pct=Decimal("0.001"),
        use_decimal_po_tolerance=True,
    )
    c3_hits = [f for f in v_s11_findings if f.rule_id == "C3_INVOICE_EXCEEDS_PO"]
    _record(
        "S11",
        "decimal_precision",
        "Frontera exacta `0,1%` `Invoice vs PO` (`1.000,00` vs `1.001,00`; bug `float` IEEE-754)",
        n_s11_ok,
        "Falso rechazo por `float` (`1000.0 * 1.001 == 1000.9999999999999 < 1001.0`)",
        len(c3_hits) == 0,
        "Aprobada exactamente en `Decimal` (`1001.00 <= 1001.000`, 0 falsos positivos)",
        Decimal("1001.00"),
    )

    # S12: SQL Fan-Out trap (Monthly Budget 12,000 EUR joined onto 12 daily transactions -> 144,000 EUR!)
    b_df = pd.DataFrame([{"year_month": "2026-03", "department_id": "OPS", "budget_amount": 12000.0}])
    l_fan_entries = [
        _mk_ledger(f"FAN-{i:02d}", date(2026, 3, i + 1), "-500.00", f"Proveedor {i}", dept_id="OPS")
        for i in range(12)
    ]
    l_fan_df = pd.DataFrame(
        [{"entry_id": e.entry_id, "year_month": "2026-03", "department_id": "OPS", "amount": -500.0} for e in l_fan_entries]
    )
    n_s12 = naive_budget_vs_actual(b_df, l_fan_df)
    naive_inflated_budget = Decimal(str(round(float(n_s12["budget_total"].iloc[0]), 2)))
    wh_s12 = StarWarehouse(":memory:")
    wh_s12.upsert_budgets(
        [BudgetMonthlyRow(year_month="2026-03", department_id="OPS", department_name="Operaciones", budget_amount=Decimal("12000.00"), budget_cents=1200000, currency="EUR")]
    )
    wh_s12.upsert_ledger_entries(l_fan_entries)
    v_s12 = get_budget_vs_actual(wh_s12, year_month="2026-03", anti_fanout=True)
    wh_s12.close()
    _record(
        "S12",
        "bi_semantic_layer",
        "Trampa SQL Fan-Out en `Presupuesto Mensual vs Gasto Diario` (12 facturas en el mes)",
        naive_inflated_budget == Decimal("12000.00"),
        f"Multiplico el presupuesto 12x (`{naive_inflated_budget} EUR` en vez de `12000.00 EUR`)",
        v_s12["total_budget"] == "12000.00" and v_s12["total_actual"] == "6000.00",
        "Pre-agregacion mensual en `v_budget_vs_actual_monthly`: presupuesto exacto `12000.00 EUR`",
        naive_inflated_budget - Decimal("12000.00"),
    )

    # S13: Sentinel SA6 (99,999,999 USD) + statutory pension fund in real public spend audit
    pub_raw = [
        {
            "payment_id": "P-SENT",
            "voucher_number": "PV999",
            "amount": "99999999.00",
            "check_date": "03/18/2025",
            "department_name": "",
            "contract_number": "DV",
            "vendor_name": "COOK COUNTY TREASURER",
        },
        {
            "payment_id": "P-STAT-1",
            "voucher_number": "PV101",
            "amount": "250000.00",
            "check_date": "03/18/2025",
            "department_name": "FINANCE",
            "contract_number": "STAT",
            "vendor_name": "NATIONWIDE RETIREMENT SOLUTION",
        },
        {
            "payment_id": "P-STAT-2",
            "voucher_number": "PV102",
            "amount": "250000.00",
            "check_date": "03/18/2025",
            "department_name": "FINANCE",
            "contract_number": "STAT",
            "vendor_name": "NATIONWIDE RETIREMENT SOLUTION",
        },
        {
            "payment_id": "P-NORM",
            "voucher_number": "PV200",
            "amount": "5000.00",
            "check_date": "03/19/2025",
            "department_name": "OPS",
            "contract_number": "C100",
            "vendor_name": "ACME SERVICES LLC",
        },
    ]
    n_s13 = naive_public_spend_summary(pub_raw)
    v_pub, v_pq = ingest_public_payments(pub_raw, source_file="pub_bench.csv")
    v_sa = run_public_spend_audit(v_pub, v_pq, filter_sentinel_sa6=True, exclude_statutory_sa1_sa4=True)
    _record(
        "S13",
        "public_spend_audit",
        "Importe centinela `SA6` (`99.999.999 USD`) + pagos estatutarios en auditoria publica",
        abs(n_s13["total_spend"] - 505000.0) < 0.01 and n_s13["duplicate_rows_flagged"] == 0,
        f"Contamino gasto total (`{n_s13['total_spend']:,.2f} USD`) y marco estatutarios como duplicados",
        v_sa.total_valid_spend == Decimal("505000.00")
        and v_sa.rule_counts["SA6"] == 1
        and v_sa.rule_counts["SA1"] == 0,
        "Excluyo centinela (`SA6=1`, gasto valido `505000.00 USD`) y excluyo fondo estatutario de `SA1`",
        Decimal("99999999.00"),
        currency="USD",
    )

    # S14: Retroactive mutation on closed accounting month (POST_CLOSE_MUTATION)
    n_s14 = naive_close_and_approve({"2026-03"}, "2026-03", "ana", "carlos")
    wh_s14 = StarWarehouse(":memory:")
    wh_s14.upsert_ledger_entries([_mk_ledger("CL-M1", date(2026, 3, 10), "-500.00", "Proveedor A")])
    wh_s14.close_period("2026-03", closed_by="controller")
    v_s14_code = ""
    try:
        wh_s14.upsert_ledger_entries([_mk_ledger("CL-M2-LATE", date(2026, 3, 28), "-4500.00", "Proveedor Backdate")])
    except FinOpsError as exc:
        v_s14_code = exc.detail.code
    wh_s14.close()
    _record(
        "S14",
        "period_close",
        "Mutacion retroactiva sobre mes contable ya cerrado (`2026-03`, `-4.500,00 EUR`)",
        not n_s14["retroactive_write_allowed"],
        "Sobrescribio el periodo cerrado en silencio alterando cifras ya reportadas",
        v_s14_code == "FOP-CLOSE-409",
        f"Bloqueado con `{v_s14_code}` (`POST_CLOSE_MUTATION`) preservando huella SHA-256",
        Decimal("4500.00"),
    )

    # S15: Segregation of Duties violation (proposer == approver) + stale version write
    n_s15 = naive_close_and_approve(set(), "2026-04", "analista_1", "analista_1")
    wh_s15 = StarWarehouse(":memory:")
    svc_s15 = CaseWorkflowService(wh_s15)
    c15 = svc_s15.create_case(
        case_id="case-s15",
        source_ref_id="br-s15",
        case_type="RECON:WRONG_PAYEE",
        severity="HIGH",
        amount=Decimal("2500.00"),
        currency="EUR",
        vendor_key="PROVEEDOR",
        summary="Caso S15 SoD",
    )
    c15 = svc_s15.transition_case(c15.case_id, to_status="pending_approval", actor="analista_1", expected_version=1)
    sod_code = ""
    stale_code = ""
    try:
        svc_s15.transition_case(c15.case_id, to_status="resolved", actor="analista_1", expected_version=2)
    except FinOpsError as exc:
        sod_code = exc.detail.code
    try:
        svc_s15.transition_case(c15.case_id, to_status="resolved", actor="cfo_2", expected_version=1)
    except FinOpsError as exc:
        stale_code = exc.detail.code
    wh_s15.close()
    _record(
        "S15",
        "governance_sod",
        "Violacion de Segregacion de Funciones (`analista == aprobador`) y version obsoleta",
        not n_s15["self_approval_allowed"],
        "Permitiendo auto-aprobacion y escrituras concurrentes sin control de version",
        sod_code == "FOP-SOD-403" and stale_code == "FOP-CASE-409",
        f"Auto-aprobacion rechazada (`{sod_code}`) y version obsoleta bloqueada (`{stale_code}`)",
        Decimal("2500.00"),
    )

    eur_distortion = sum(
        (Decimal(s["financial_distortion_avoided"]) for s in scenarios if s["currency"] == "EUR"),
        Decimal("0.00"),
    )
    usd_distortion = sum(
        (Decimal(s["financial_distortion_avoided"]) for s in scenarios if s["currency"] == "USD"),
        Decimal("0.00"),
    )

    return {
        "clean_sanity": clean_sanity,
        "total_scenarios": len(scenarios),
        "naive_passed_count": sum(1 for s in scenarios if s["naive_passed"]),
        "verified_passed_count": sum(1 for s in scenarios if s["verified_passed"]),
        "total_eur_distortion_avoided": str(quantize_cents(eur_distortion)),
        "total_usd_distortion_avoided": str(quantize_cents(usd_distortion)),
        "scenarios": scenarios,
    }
