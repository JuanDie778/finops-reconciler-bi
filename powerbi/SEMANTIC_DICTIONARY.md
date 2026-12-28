# Diccionario Semántico de KPIs (`powerbi/SEMANTIC_DICTIONARY.md`)

Gobernanza formal de la capa semántica compartida entre **SQL (`sql/semantic_views.sql`)**, **DuckDB/Parquet** y **Power BI Desktop (`powerbi/semantic_measures.dax`)**. Ningún cálculo financiero debe inventarse en tarjetas aisladas del visual: toda medida sigue estas definiciones al céntimo.

---

## 1. Arquitectura del Modelo en Estrella

| Tabla | Rol | Grano exacto | Clave primaria | Relación principal |
| :--- | :--- | :--- | :--- | :--- |
| `dim_date` | Dimensión | 1 fila por día natural (`YYYY-MM-DD`) | `date_key` | `1:N` hacia `fact_ledger_entries[booking_date]`, `fact_bank_movements[booking_date]` y `fact_budget_monthly[month_start_date]` |
| `dim_vendor` | Dimensión | 1 fila por proveedor normalizado (`vendor_key`) | `vendor_key` | `1:N` hacia `fact_ledger_entries`, `fact_bank_movements`, `fact_spend_audit_findings` |
| `dim_account` | Dimensión | 1 fila por cuenta bancaria/caja | `account_id` | `1:N` hacia `fact_bank_movements` y `fact_ledger_entries` |
| `dim_department` | Dimensión | 1 fila por centro de coste/departamento | `department_id` | `1:N` hacia `fact_ledger_entries` y `fact_budget_monthly` |
| `fact_ledger_entries` | Hecho | 1 fila por asiento/factura ERP | `entry_id` | Grano diario/transaccional |
| `fact_bank_movements` | Hecho | 1 fila por apunte bancario deduplicado | `txn_id` | Grano diario/transaccional (`dedup_key` único) |
| `fact_reconciliation_bridges` | Hecho | 1 fila por resultado de cruce 3 vías | `bridge_id` | 1:1, 1:N (remesas), N:1 (plazos), opt-out o break |
| `fact_budget_monthly` | Hecho | 1 fila por `(year_month, department_id, currency)` | `(year_month, department_id, currency)` | **Grano mensual** (`month_start_date` -> `dim_date[date_key]` `1:N`; nunca cruzar directo contra `fact_ledger_entries` sin pre-agregación) |
| `fact_spend_audit_findings` | Hecho | 1 fila por hallazgo `C1–C8` o `SA1–SA6` | `finding_id` | Hallazgos vectorizados de auditoría |

---

## 2. Catálogo Gobernado de KPIs

| KPI | Vista SQL / Medida DAX | Fórmula Exacta | Exclusiones Obligatorias | Regla de Ausencia (`D47/D48`) |
| :--- | :--- | :--- | :--- | :--- |
| **Operating Inflows** | `v_executive_kpis.operating_inflows_cents / 100` · `[Operating Inflows EUR]` | Suma de `fact_bank_movements[amount_cents] > 0` | Excluye `classification = 'INTERNAL_TRANSFER'` | Si el periodo filtrado no tiene movimientos bancarios ni asientos, devuelve `BLANK()` / `NO_DATA` (nunca `0,00 EUR`). |
| **Operating Outflows** | `v_executive_kpis.operating_outflows_cents / 100` · `[Operating Outflows EUR]` | Suma de `-fact_bank_movements[amount_cents]` donde `< 0` | Excluye `classification = 'INTERNAL_TRANSFER'` | Devuelve `BLANK()` / `NO_DATA` si no existen filas cargadas en el periodo. |
| **Net Operating Cash** | `[Operating Inflows EUR] - [Operating Outflows EUR]` | Diferencia exacta de entradas menos salidas operativas | Excluye traspasos propios (`D23`) | Propaga `BLANK()` / `NO_DATA`. |
| **Operating Ledger Spend** | `v_executive_kpis.operating_ledger_spend_cents / 100` · `[Operating Ledger Spend EUR]` | Suma de `-fact_ledger_entries[amount_cents]` (`INVOICE`, `EXPENSE`) | Excluye `INTERNAL_TRANSFER` y `is_sentinel = 1` (`SA6`) | Incluye `RECON_OPT_OUT_CASH` (`D3`) porque el efectivo sí es gasto real del negocio. |
| **Monthly Budget** | `v_budget_vs_actual_monthly.budget_cents / 100` · `[Monthly Budget EUR]` | `SUM(fact_budget_monthly[budget_cents]) / 100` | Agregado al grano `(year_month, department_id)` | Nunca usa `RELATED` ni `LEFT JOIN` directo a transacciones diarias (evita *fan-out* `N x`). |
| **Budget Variance** | `[Monthly Budget EUR] - [Operating Ledger Spend EUR]` | Positivo = ahorro bajo presupuesto; negativo = sobrecoste | Mantiene ambas tablas independientes en el modelo estrella | `DIVIDE([Budget Variance EUR], [Monthly Budget EUR])` evita división por cero. |
| **Reconciliation Clean Rate %** | `clean_bridges / total_bridges` · `[Reconciliation Clean Rate %]` | `DIVIDE([Clean Bridges], [Total Bridges])` | Cuenta `MATCHED*`, `RECON_OPT_OUT_CASH` e `INTERNAL_TRANSFER` como limpios | Devuelve `BLANK()` cuando `[Total Bridges] = 0`. |
| **Open Break Exposure** | `v_executive_kpis.break_exposure_cents / 100` · `[Open Break Exposure EUR]` | Suma de `ABS(delta_amount_cents)` para roturas abiertas, y `ABS(bank_amount_cents)` (o `ledger_amount_cents`) para `WRONG_PAYEE` / `CURRENCY_MISMATCH` | Excluye estados limpios (`MATCHED*`, `RECON_OPT_OUT_CASH`, `INTERNAL_TRANSFER`) | Evita reportar `0,00 EUR` de exposición en pagos enviados al beneficiario equivocado (`WRONG_PAYEE`). |
| **Potential Duplicate Recovery** | `v_spend_audit_summary` (`SA1 + SA2`) · `[Potential Duplicate Recovery]` | Exposición deduplicada recuperable en `SA1` y `SA2` (paridad exacta Python == SQL == DAX) | Excluye entidades estatutarias (`SA1–SA4`) y centinelas (`SA6`); solapes `SA1+SA2` contabilizan recuperación una sola vez | Separada estrictamente de `Total Value Under Review` (`SA1–SA5`, también deduplicada por `payment_id`). |
| **Cash Bridge Diff** | `v_cash_bridge.balance_diff_cents` | `(opening + inflows - outflows) - closing` | Incluye todos los apuntes de la cuenta bancaria | Debe ser exactamente **`0`** al céntimo en todos los extractos verificados. |
