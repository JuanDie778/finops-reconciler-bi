"""Clean 7-sheet accounting/BI Excel exporter (openpyxl, exact numeric Decimal cells, zero clutter)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from finops_reconciler_bi.controls.spend_audit import SpendAuditSummary
from finops_reconciler_bi.domain.money import cents_to_decimal, quantize_cents
from finops_reconciler_bi.warehouse.case_workflow import CaseWorkflowService
from finops_reconciler_bi.warehouse.semantic_layer import (
    get_budget_vs_actual,
    get_cash_bridge,
    get_executive_kpis,
    list_all_bridges,
)
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse

_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill(start_color="1F3864", end_color="1F3864", fill_type="solid")
_SUBHEADER_FONT = Font(bold=True, color="1F3864")
_MONEY_FMT = "#,##0.00"


def _apply_money_formats(ws: Any) -> None:
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, Decimal):
                cell.number_format = _MONEY_FMT


def _style_table_sheet(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="left", vertical="center")
    for row in rows:
        ws.append(row)
    _apply_money_formats(ws)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(max(1, len(headers)))}{max(1, len(rows) + 1)}"
    _autofit_columns(ws)


def _autofit_columns(ws: Any) -> None:
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val = "" if cell.value is None else str(cell.value)
            max_len = max(max_len, min(len(val), 60))
        ws.column_dimensions[col_letter].width = max(12, max_len + 3)


def export_finops_workbook(
    warehouse: StarWarehouse,
    xlsx_path: Path | str,
    *,
    spend_audit: SpendAuditSummary | None = None,
    duckdb_parity: dict[str, Any] | None = None,
) -> Path:
    """Export the 7-sheet executive/accounting workbook directly from the governed Star Warehouse."""
    out_path = Path(xlsx_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()
    # -------------------------------------------------------------------------
    # Sheet 1: Resumen_KPIs
    # -------------------------------------------------------------------------
    ws_kpi = wb.active
    assert ws_kpi is not None
    ws_kpi.title = "Resumen_KPIs"

    kpis = get_executive_kpis(warehouse)
    bridge = get_cash_bridge(warehouse)
    bva = get_budget_vs_actual(warehouse)
    cases = CaseWorkflowService(warehouse).list_cases()
    quarantine = warehouse.list_quarantine()
    closes = warehouse.list_period_closes()

    ws_kpi.append(["Seccion", "Metrica", "Valor", "Unidad / Nota"])
    for col_idx in range(1, 5):
        c = ws_kpi.cell(row=1, column=col_idx)
        c.font = _HEADER_FONT
        c.fill = _HEADER_FILL

    if kpis["status"] == "OK":
        s = kpis["summary"]
        ws_kpi.append(["Tesoreria Operativa", "Operating Inflows (excl. traspasos)", quantize_cents(s["operating_inflows"]), "EUR"])
        ws_kpi.append(["Tesoreria Operativa", "Operating Outflows (excl. traspasos)", quantize_cents(s["operating_outflows"]), "EUR"])
        ws_kpi.append(["Tesoreria Operativa", "Net Operating Cash", quantize_cents(s["net_operating_cash"]), "EUR"])
        ws_kpi.append(["Exclusiones D23/D3", "Traspasos Internos Excluidos", quantize_cents(s["excluded_internal_transfers"]), "EUR (no infla gasto/ingreso)"])
        ws_kpi.append(["Exclusiones D23/D3", "Gasto en Efectivo (Opt-Out D3)", quantize_cents(s["cash_opt_out_spend"]), "EUR (sin falsa rotura bancaria)"])
        ws_kpi.append(["Conciliacion 3 Vias", "Puentes Limpios / Total", f"{s['clean_bridges']} / {s['total_bridges']}", f"{s['clean_rate_pct']}%"])
        ws_kpi.append(["Conciliacion 3 Vias", "Exposicion Abierta de Excepciones", quantize_cents(s["break_exposure"]), f"EUR ({s['break_bridges']} breaks)"])
    else:
        ws_kpi.append(["Tesoreria Operativa", "Estado", "NO_DATA", kpis["note"]])

    if bva["status"] == "OK":
        ws_kpi.append(["Presupuesto Anti-Fan-Out", "Presupuesto Mensual Total", quantize_cents(bva["total_budget"]), "EUR (grano mensual exacto)"])
        ws_kpi.append(["Presupuesto Anti-Fan-Out", "Gasto Real Operativo Total", quantize_cents(bva["total_actual"]), "EUR"])
        ws_kpi.append(["Presupuesto Anti-Fan-Out", "Desviacion Total (Presup - Real)", quantize_cents(bva["total_variance"]), "EUR"])

    ws_kpi.append(["Gobierno", "Casos de Excepcion SoD", len(cases), "Workflow con proposer != approver"])
    ws_kpi.append(["Gobierno", "Filas en Cuarentena (0 silent drops)", len(quarantine), "Preservadas integras para auditoria"])
    ws_kpi.append(["Gobierno", "Periodos Cerrados (SHA-256)", len(closes), "Inmutables ante mutaciones retroactivas"])

    if duckdb_parity is not None:
        ws_kpi.append(
            [
                "Paridad SQLite vs DuckDB/Parquet",
                "Paridad Exacta al Centimo",
                "OK" if duckdb_parity.get("parity_ok") else "MISMATCH",
                f"Budget={duckdb_parity['duckdb_parquet']['total_budget']} EUR, Actual={duckdb_parity['duckdb_parquet']['total_actual']} EUR",
            ]
        )

    if spend_audit is not None:
        ws_kpi.append(["Spend Audit Chicago Real", "Filas Publicas Validas Cargadas", spend_audit.total_rows_loaded, f"{spend_audit.unique_vendors} proveedores reales"])
        ws_kpi.append(["Spend Audit Chicago Real", "Gasto Publico Valido (excl. SA6)", spend_audit.total_valid_spend, "USD"])
        ws_kpi.append(["Spend Audit Chicago Real", "Potential Duplicate Recovery (SA1+SA2)", spend_audit.potential_duplicate_recovery, "USD (recuperacion potencial)"])
        ws_kpi.append(["Spend Audit Chicago Real", "Total Value Under Review (SA1-SA5)", spend_audit.total_value_under_review, "USD (deduplicado por payment_id)"])
        ws_kpi.append(["Spend Audit Chicago Real", "Tiempo Ejecucion Vectorizada", f"{spend_audit.runtime_ms:.1f} ms", "0 iterrows"])
    else:
        with warehouse.lock:
            sa_sum = warehouse.conn.execute(
                """
                SELECT
                    COUNT(*) AS cnt,
                    COALESCE(SUM(CASE WHEN rule_id IN ('SA1', 'SA2') THEN potential_recovery_cents ELSE 0 END), 0) AS rec_cents
                FROM fact_spend_audit_findings
                WHERE category = 'SPEND_AUDIT'
                """
            ).fetchone()
        if sa_sum and int(sa_sum["cnt"]) > 0:
            ws_kpi.append(["Spend Audit Chicago Real", "Hallazgos Guardados en Warehouse", int(sa_sum["cnt"]), "Desde fact_spend_audit_findings"])
            ws_kpi.append(["Spend Audit Chicago Real", "Potential Duplicate Recovery (SA1+SA2)", cents_to_decimal(int(sa_sum["rec_cents"])), "USD (paridad exacta SQL)"])

    ws_kpi.append([])
    ws_kpi.append(["Puente de Saldos por Cuenta Bancaria", "Opening", "Inflows - Outflows", "Closing / Diff"])
    row_sub = ws_kpi.max_row
    for col_idx in range(1, 5):
        ws_kpi.cell(row=row_sub, column=col_idx).font = _SUBHEADER_FONT
    for acct in bridge:
        ws_kpi.append(
            [
                f"{acct['account_id']} ({acct['source_format']})",
                f"{acct['opening_balance']} {acct['currency']}",
                f"+{acct['total_inflows']} / -{acct['total_outflows']}",
                f"Cierre={acct['computed_closing']} (Reportado={acct['reported_closing']}, Diff={acct['balance_diff']})",
            ]
        )
    _apply_money_formats(ws_kpi)
    ws_kpi.freeze_panes = "A2"
    _autofit_columns(ws_kpi)

    # -------------------------------------------------------------------------
    # Sheet 2: Puente_Conciliacion
    # -------------------------------------------------------------------------
    ws_br = wb.create_sheet("Puente_Conciliacion")
    all_bridges = list_all_bridges(warehouse)
    _style_table_sheet(
        ws_br,
        [
            "bridge_id",
            "status",
            "period_ym",
            "ledger_entry_ids",
            "bank_txn_ids",
            "ledger_amount",
            "bank_amount",
            "delta_amount",
            "currency",
            "rule_applied",
            "notes",
        ],
        [
            [
                b["bridge_id"],
                b["status"],
                b["period_ym"],
                ", ".join(b["ledger_entry_ids"]),
                ", ".join(b["bank_txn_ids"]),
                quantize_cents(b["ledger_amount"]),
                quantize_cents(b["bank_amount"]),
                quantize_cents(b["delta_amount"]),
                b["currency"],
                b["rule_applied"],
                b["notes"],
            ]
            for b in all_bridges
        ],
    )

    # -------------------------------------------------------------------------
    # Sheet 3: Casos_Excepcion_SoD
    # -------------------------------------------------------------------------
    ws_cases = wb.create_sheet("Casos_Excepcion_SoD")
    _style_table_sheet(
        ws_cases,
        [
            "case_id",
            "source_ref_id",
            "case_type",
            "status",
            "version",
            "severity",
            "amount",
            "currency",
            "vendor_key",
            "proposer",
            "approver",
            "summary",
        ],
        [
            [
                c.case_id,
                c.source_ref_id,
                c.case_type,
                c.status,
                c.version,
                c.severity,
                c.amount,
                c.currency,
                c.vendor_key,
                c.proposer or "",
                c.approver or "",
                c.summary,
            ]
            for c in cases
        ],
    )

    # -------------------------------------------------------------------------
    # Sheet 4: Presupuesto_vs_Real
    # -------------------------------------------------------------------------
    ws_bva = wb.create_sheet("Presupuesto_vs_Real")
    _style_table_sheet(
        ws_bva,
        [
            "year_month",
            "department_id",
            "department_name",
            "currency",
            "budget_amount",
            "actual_spend",
            "variance",
            "variance_pct",
            "tx_count",
            "has_budget",
            "has_actuals",
        ],
        [
            [
                r["year_month"],
                r["department_id"],
                r["department_name"],
                r["currency"],
                quantize_cents(r["budget_amount"]),
                quantize_cents(r["actual_spend"]),
                quantize_cents(r["variance"]),
                r["variance_pct"] if r["variance_pct"] is not None else "N/A",
                r["tx_count"],
                "SI" if r["has_budget"] else "NO",
                "SI" if r["has_actuals"] else "NO",
            ]
            for r in bva.get("rows", [])
        ],
    )

    # -------------------------------------------------------------------------
    # Sheet 5: Spend_Audit_Chicago_Real
    # -------------------------------------------------------------------------
    ws_sa = wb.create_sheet("Spend_Audit_Chicago_Real")
    sa_rows: list[list[Any]] = []
    if spend_audit is not None:
        sorted_findings = sorted(
            spend_audit.findings,
            key=lambda f: (
                0 if f.rule_id in ("SA1", "SA2", "SA6") else 1,
                -abs(f.potential_recovery),
                -abs(f.amount),
                f.finding_id,
            ),
        )
        for f in sorted_findings[:500]:
            sa_rows.append(
                [
                    f.finding_id,
                    f.rule_id,
                    f.severity,
                    f.entity_id,
                    f.vendor_key,
                    f.department_name,
                    f.period_ym,
                    f.amount,
                    f.potential_recovery,
                    "SI" if f.is_sentinel else "NO",
                    f.currency,
                    f.detail,
                ]
            )
    else:
        with warehouse.lock:
            db_sa_rows = warehouse.conn.execute(
                """
                SELECT * FROM fact_spend_audit_findings
                WHERE category = 'SPEND_AUDIT'
                ORDER BY
                    CASE WHEN rule_id IN ('SA1', 'SA2', 'SA6') THEN 0 ELSE 1 END,
                    ABS(potential_recovery_cents) DESC,
                    ABS(amount_cents) DESC,
                    finding_id
                LIMIT 500
                """
            ).fetchall()
        for r in db_sa_rows:
            sa_rows.append(
                [
                    r["finding_id"],
                    r["rule_id"],
                    r["severity"],
                    r["entity_id"],
                    r["vendor_key"],
                    r["department_name"],
                    r["period_ym"],
                    cents_to_decimal(int(r["amount_cents"])),
                    cents_to_decimal(int(r["potential_recovery_cents"])),
                    "SI" if int(r["is_sentinel"]) else "NO",
                    r["currency"],
                    r["detail"],
                ]
            )
    _style_table_sheet(
        ws_sa,
        [
            "finding_id",
            "rule_id",
            "severity",
            "entity_id",
            "vendor_key",
            "department_name",
            "period_ym",
            "amount",
            "potential_recovery",
            "is_sentinel",
            "currency",
            "detail",
        ],
        sa_rows,
    )

    # -------------------------------------------------------------------------
    # Sheet 6: Cuarentena_Datos
    # -------------------------------------------------------------------------
    ws_q = wb.create_sheet("Cuarentena_Datos")
    _style_table_sheet(
        ws_q,
        [
            "quarantine_id",
            "source_file",
            "source_format",
            "row_number",
            "reason_code",
            "reason_detail",
            "raw_payload_json",
        ],
        [
            [
                q["quarantine_id"],
                q["source_file"],
                q["source_format"],
                q["row_number"],
                q["reason_code"],
                q["reason_detail"],
                q["raw_payload_json"],
            ]
            for q in quarantine
        ],
    )

    # -------------------------------------------------------------------------
    # Sheet 7: Cierre_Mensual
    # -------------------------------------------------------------------------
    ws_cl = wb.create_sheet("Cierre_Mensual")
    _style_table_sheet(
        ws_cl,
        [
            "period_ym",
            "status",
            "closed_by",
            "closed_at",
            "ledger_count",
            "bank_count",
            "total_inflows",
            "total_outflows",
            "net_cash",
            "fingerprint_sha256",
        ],
        [
            [
                c["period_ym"],
                c["status"],
                c["closed_by"],
                c["closed_at"],
                c["ledger_count"],
                c["bank_count"],
                cents_to_decimal(int(c["total_inflows_cents"])),
                cents_to_decimal(int(c["total_outflows_cents"])),
                cents_to_decimal(int(c["net_cash_cents"])),
                c["fingerprint_sha256"],
            ]
            for c in closes
        ],
    )

    wb.save(out_path)
    return out_path
