"""Deterministic 1-page executive diagnostic memo generator (Markdown, zero unescaped '$')."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from finops_reconciler_bi.controls.spend_audit import SpendAuditSummary
from finops_reconciler_bi.warehouse.case_workflow import CaseWorkflowService
from finops_reconciler_bi.warehouse.semantic_layer import (
    get_budget_vs_actual,
    get_cash_bridge,
    get_executive_kpis,
    list_unreconciled_bridges,
)
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse


def generate_diagnostic_memo(
    warehouse: StarWarehouse,
    memo_path: Path | str,
    *,
    spend_audit: SpendAuditSummary | None = None,
    duckdb_parity: dict[str, Any] | None = None,
) -> Path:
    """Render an auditable executive diagnostic memo with traceable IDs and concrete next actions."""
    out_path = Path(memo_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    kpis = get_executive_kpis(warehouse)
    bridge = get_cash_bridge(warehouse)
    bva = get_budget_vs_actual(warehouse)
    breaks = list_unreconciled_bridges(warehouse)
    cases = CaseWorkflowService(warehouse).list_cases()
    quarantine = warehouse.list_quarantine()

    lines: list[str] = [
        "# Memo Diagnóstico Ejecutivo FinOps & BI",
        "",
        f"**Generado (UTC):** `{datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S')}Z`  ",
        "**Motor:** `finops-reconciler-bi` (aritmética `Decimal` pura, capa semántica gobernada anti-fan-out, cero llamadas externas de IA).",
        "",
        "---",
        "",
        "## 1. Resumen de Tesorería y Puente de Caja",
        "",
    ]

    if kpis["status"] == "OK":
        s = kpis["summary"]
        lines.extend(
            [
                f"- **Entradas operativas (excl. traspasos):** `{s['operating_inflows']} EUR`",
                f"- **Salidas operativas (excl. traspasos):** `{s['operating_outflows']} EUR`",
                f"- **Flujo de caja operativo neto:** `{s['net_operating_cash']} EUR`",
                f"- **Traspasos entre cuentas propias excluidos (`D23`):** `{s['excluded_internal_transfers']} EUR` (evita doble conteo en gastos e ingresos).",
                f"- **Gasto en efectivo / caja chica (`D3`):** `{s['cash_opt_out_spend']} EUR` (incluido en gasto operativo sin generar falsas roturas bancarias).",
                f"- **Tasa de conciliación limpia:** `{s['clean_rate_pct']}%` (`{s['clean_bridges']}/{s['total_bridges']}` puentes; `{s['break_bridges']}` excepciones abiertas con exposición de `{s['break_exposure']} EUR`).",
                "",
            ]
        )
    else:
        lines.append(f"- **Estado de KPIs:** `NO_DATA` ({kpis['note']})\n")

    lines.extend(
        [
            "### Verificación de Saldos Bancarios (`opening + inflows - outflows == closing`)",
            "",
            "| Cuenta | Formato | Apertura | Entradas | Salidas | Cierre Calculado | Reportado | Diferencia |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for acct in bridge:
        lines.append(
            f"| `{acct['account_id']}` | `{acct['source_format']}` | "
            f"{acct['opening_balance']} {acct['currency']} | {acct['total_inflows']} | "
            f"{acct['total_outflows']} | {acct['computed_closing']} | "
            f"{acct['reported_closing']} | `{acct['balance_diff']}` |"
        )
    lines.append("")

    # 2. Budget vs Actual
    lines.extend(
        [
            "## 2. Control Presupuestario Mensual (Sin Fan-Out SQL)",
            "",
        ]
    )
    if bva["status"] == "OK":
        lines.extend(
            [
                f"- **Presupuesto mensual total gobernado:** `{bva['total_budget']} EUR` · **Gasto real operativo:** `{bva['total_actual']} EUR` · **Desviación:** `{bva['total_variance']} EUR`.",
                "",
                "| Periodo | Departamento | Presupuesto | Gasto Real | Desviación | Transacciones |",
                "| :--- | :--- | ---: | ---: | ---: | ---: |",
            ]
        )
        for r in bva["rows"]:
            lines.append(
                f"| `{r['year_month']}` | {r['department_name']} (`{r['department_id']}`) | "
                f"{r['budget_amount']} {r['currency']} | {r['actual_spend']} {r['currency']} | "
                f"{r['variance']} {r['currency']} | {r['tx_count']} |"
            )
        lines.append("")
    if duckdb_parity is not None:
        status_txt = "VERIFICADA AL CENTIMO" if duckdb_parity.get("parity_ok") else "DIVERGENTE"
        lines.append(
            f"- **Paridad SQLite vs DuckDB/Parquet (para Power BI Desktop):** `{status_txt}` "
            f"(Budget `{duckdb_parity['duckdb_parquet']['total_budget']} EUR`, "
            f"Actual `{duckdb_parity['duckdb_parquet']['total_actual']} EUR`)."
        )
        lines.append("")

    # 3. Open Reconciliation Breaks & SoD Cases
    lines.extend(
        [
            "## 3. Excepciones Prioritarias de Conciliación y Control (Trazabilidad Exacta)",
            "",
            f"- **Roturas de conciliación abiertas:** `{len(breaks)}` · **Casos en cola SoD (`proposer != approver`):** `{len(cases)}` · **Filas en cuarentena (`0` descartes silenciosos):** `{len(quarantine)}`.",
            "",
        ]
    )
    if breaks:
        lines.extend(
            [
                "| Puente | Estado | Periodo | ERP IDs | Banco IDs | Delta | Motivo |",
                "| :--- | :--- | :--- | :--- | :--- | ---: | :--- |",
            ]
        )
        for br in breaks:
            l_ids = ", ".join(br["ledger_entry_ids"]) or "-"
            b_ids = ", ".join(br["bank_txn_ids"]) or "-"
            lines.append(
                f"| `{br['bridge_id']}` | `{br['status']}` | `{br['period_ym']}` | "
                f"`{l_ids}` | `{b_ids}` | `{br['delta_amount']} {br['currency']}` | {br['notes']} |"
            )
        lines.append("")

    if quarantine:
        lines.append("### Muestra de Filas Retenidas en Cuarentena")
        lines.append("")
        for q in quarantine[:8]:
            lines.append(
                f"- `{q['quarantine_id']}` (`{q['source_file']}`, fila `{q['row_number']}`): "
                f"**`{q['reason_code']}`** — {q['reason_detail']}"
            )
        if len(quarantine) > 8:
            lines.append(f"- *(y `{len(quarantine) - 8}` filas adicionales registradas íntegras en la pestaña `Cuarentena_Datos`)*")
        lines.append("")

    # 4. Real Public Spend Audit (Chicago)
    if spend_audit is not None:
        lines.extend(
            [
                "## 4. Auditoría Vectorizada sobre Pagos Públicos Reales (Ciudad de Chicago)",
                "",
                f"- **Volumen auditado:** `{spend_audit.total_rows_loaded}` pagos reales válidos (`{spend_audit.unique_vendors}` proveedores) + `{spend_audit.quarantine_count}` filas reales retenidas en cuarentena (fechas truncadas Socrata) en **`{spend_audit.runtime_ms:.1f} ms`**.",
                f"- **Calidad real observada:** `{spend_audit.missing_department_count}` filas sin departamento (`{spend_audit.missing_department_pct:.2f}%`), `{spend_audit.negative_amount_count}` importes negativos, `{spend_audit.statutory_rows_count}` pagos a entidades estatutarias excluidos de `SA1–SA4` y `{spend_audit.sentinel_rows_count}` importe centinela `SA6` (`99,999,999.00 USD`) excluido del gasto válido.",
                f"- **Gasto público válido (excl. centinela `SA6`):** `{spend_audit.total_valid_spend} USD`.",
                f"- **Recuperación potencial por duplicados (`SA1 + SA2`):** **`{spend_audit.potential_duplicate_recovery} USD`** (separada explícitamente de `Total Value Under Review`).",
                f"- **Valor total bajo revisión (`SA1–SA5`):** `{spend_audit.total_value_under_review} USD` (`SA1={spend_audit.rule_counts['SA1']}`, `SA2={spend_audit.rule_counts['SA2']}`, `SA3={spend_audit.rule_counts['SA3']}`, `SA4={spend_audit.rule_counts['SA4']}`, `SA5={spend_audit.rule_counts['SA5']}`, `SA6={spend_audit.rule_counts['SA6']}`).",
                "",
            ]
        )

    # 5. Concrete Recommendations
    lines.extend(
        [
            "## 5. Acciones Inmediatas Recomendadas para Finanzas / Controller",
            "",
            "1. **Investigar y bloquear pagos con beneficiario divergente (`WRONG_PAYEE`) y exceso sobre pedido (`C3_INVOICE_EXCEEDS_PO`)** antes de liberar nuevas remesas SEPA.",
            "2. **Resolver las filas en `Cuarentena_Datos`** corrigiendo las notas incrustadas en la columna de importe bancario y las fechas truncadas en origen.",
            "3. **Cerrar el flujo de excepciones respetando Segregación de Funciones (`proposer != approver`)** mediante `POST /v1/cases/{id}/transition`.",
            "4. **Ejecutar el cierre mensual inmutable (`finops-bi close-month --period YYYY-MM`)** una vez resueltas las partidas abiertas del periodo y refrescar `outputs/star_parquet/` en Power BI Desktop.",
            "",
        ]
    )

    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path
