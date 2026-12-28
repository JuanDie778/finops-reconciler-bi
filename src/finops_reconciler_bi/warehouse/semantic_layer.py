"""Governed semantic layer queries: anti-fan-out rollups, NO_DATA != 0.00 (D47/D48), and DuckDB parity."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from finops_reconciler_bi.domain.money import cents_to_decimal
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse


def get_executive_kpis(
    warehouse: StarWarehouse,
    *,
    period_ym: str | None = None,
) -> dict[str, Any]:
    """Return governed executive KPIs. Returns explicit status='NO_DATA' (never 0.00 EUR) for empty periods."""
    with warehouse.lock:
        if period_ym is not None:
            row = warehouse.conn.execute(
                "SELECT * FROM v_executive_kpis WHERE period_ym = ?", (period_ym,)
            ).fetchone()
            if row is None or (
                int(row["total_bank_txns"]) == 0 and int(row["total_ledger_entries"]) == 0
            ):
                return {
                    "status": "NO_DATA",
                    "period_ym": period_ym,
                    "value": None,
                    "note": f"No existen movimientos ni asientos cargados para el periodo {period_ym} (NO_DATA != 0.00 EUR).",
                }
            rows = [row]
        else:
            rows = warehouse.conn.execute("SELECT * FROM v_executive_kpis").fetchall()
            if not rows:
                return {
                    "status": "NO_DATA",
                    "period_ym": None,
                    "value": None,
                    "note": "El almacen no contiene datos cargados (NO_DATA != 0.00 EUR).",
                }

    periods_out: list[dict[str, Any]] = []
    tot_inflows_c = 0
    tot_outflows_c = 0
    tot_excluded_trf_c = 0
    tot_cash_opt_c = 0
    tot_ledger_spend_c = 0
    tot_bridges = 0
    tot_clean = 0
    tot_breaks = 0
    tot_break_exp_c = 0

    for r in rows:
        in_c = int(r["operating_inflows_cents"])
        out_c = int(r["operating_outflows_cents"])
        net_c = int(r["net_operating_cash_cents"])
        trf_c = int(r["excluded_internal_transfers_cents"])
        cash_c = int(r["cash_opt_out_spend_cents"])
        spend_c = int(r["operating_ledger_spend_cents"])
        t_br = int(r["total_bridges"])
        c_br = int(r["clean_bridges"])
        b_br = int(r["break_bridges"])
        b_exp_c = int(r["break_exposure_cents"])

        tot_inflows_c += in_c
        tot_outflows_c += out_c
        tot_excluded_trf_c += trf_c
        tot_cash_opt_c += cash_c
        tot_ledger_spend_c += spend_c
        tot_bridges += t_br
        tot_clean += c_br
        tot_breaks += b_br
        tot_break_exp_c += b_exp_c

        clean_rate = round((c_br / t_br) * 100.0, 2) if t_br > 0 else None
        periods_out.append(
            {
                "period_ym": r["period_ym"],
                "total_bank_txns": int(r["total_bank_txns"]),
                "total_ledger_entries": int(r["total_ledger_entries"]),
                "operating_inflows": str(cents_to_decimal(in_c)),
                "operating_outflows": str(cents_to_decimal(out_c)),
                "net_operating_cash": str(cents_to_decimal(net_c)),
                "excluded_internal_transfers": str(cents_to_decimal(trf_c)),
                "cash_opt_out_spend": str(cents_to_decimal(cash_c)),
                "operating_ledger_spend": str(cents_to_decimal(spend_c)),
                "total_bridges": t_br,
                "clean_bridges": c_br,
                "break_bridges": b_br,
                "clean_rate_pct": clean_rate,
                "break_exposure": str(cents_to_decimal(b_exp_c)),
            }
        )

    return {
        "status": "OK",
        "period_ym": period_ym,
        "summary": {
            "operating_inflows": str(cents_to_decimal(tot_inflows_c)),
            "operating_outflows": str(cents_to_decimal(tot_outflows_c)),
            "net_operating_cash": str(cents_to_decimal(tot_inflows_c - tot_outflows_c)),
            "excluded_internal_transfers": str(cents_to_decimal(tot_excluded_trf_c)),
            "cash_opt_out_spend": str(cents_to_decimal(tot_cash_opt_c)),
            "operating_ledger_spend": str(cents_to_decimal(tot_ledger_spend_c)),
            "total_bridges": tot_bridges,
            "clean_bridges": tot_clean,
            "break_bridges": tot_breaks,
            "clean_rate_pct": round((tot_clean / tot_bridges) * 100.0, 2) if tot_bridges > 0 else None,
            "break_exposure": str(cents_to_decimal(tot_break_exp_c)),
        },
        "periods": periods_out,
    }


def get_budget_vs_actual(
    warehouse: StarWarehouse,
    *,
    year_month: str | None = None,
    anti_fanout: bool = True,
) -> dict[str, Any]:
    """Query monthly Budget vs Actual without fan-out (or intentionally mutated for selftest)."""
    with warehouse.lock:
        if anti_fanout:
            sql = "SELECT * FROM v_budget_vs_actual_monthly"
            params: tuple[Any, ...] = ()
            if year_month is not None:
                sql += " WHERE year_month = ?"
                params = (year_month,)
            rows = warehouse.conn.execute(sql, params).fetchall()
        else:
            # Mutated naive fan-out query (used ONLY when selftest disables anti_fanout guard)
            sql = """
                SELECT
                    b.year_month,
                    b.department_id,
                    COALESCE(d.department_name, b.department_id) AS department_name,
                    b.currency,
                    SUM(b.budget_cents) AS budget_cents,
                    COALESCE(SUM(CASE WHEN l.amount_cents < 0 THEN -l.amount_cents ELSE 0 END), 0) AS actual_spend_cents,
                    SUM(b.budget_cents) - COALESCE(SUM(CASE WHEN l.amount_cents < 0 THEN -l.amount_cents ELSE 0 END), 0) AS variance_cents,
                    COUNT(l.entry_id) AS tx_count,
                    1 AS has_budget,
                    CASE WHEN COUNT(l.entry_id) > 0 THEN 1 ELSE 0 END AS has_actuals
                FROM fact_budget_monthly b
                LEFT JOIN fact_ledger_entries l
                    ON b.year_month = l.period_ym
                   AND b.department_id = l.department_id
                   AND l.classification != 'INTERNAL_TRANSFER'
                   AND l.is_sentinel = 0
                LEFT JOIN dim_department d ON b.department_id = d.department_id
            """
            params = ()
            if year_month is not None:
                sql += " WHERE b.year_month = ?"
                params = (year_month,)
            sql += " GROUP BY b.year_month, b.department_id, d.department_name, b.currency ORDER BY b.year_month, b.department_id"
            rows = warehouse.conn.execute(sql, params).fetchall()

    if not rows:
        return {
            "status": "NO_DATA",
            "year_month": year_month,
            "value": None,
            "rows": [],
            "note": f"Sin datos de presupuesto ni gasto para {year_month or 'ningun periodo'} (NO_DATA != 0.00 EUR).",
        }

    items: list[dict[str, Any]] = []
    tot_budget_c = 0
    tot_actual_c = 0
    for r in rows:
        b_c = int(r["budget_cents"])
        a_c = int(r["actual_spend_cents"])
        v_c = int(r["variance_cents"])
        tot_budget_c += b_c
        tot_actual_c += a_c
        variance_pct = round((v_c / b_c) * 100.0, 2) if b_c > 0 else None
        items.append(
            {
                "year_month": r["year_month"],
                "department_id": r["department_id"],
                "department_name": r["department_name"],
                "currency": r["currency"],
                "budget_amount": str(cents_to_decimal(b_c)),
                "actual_spend": str(cents_to_decimal(a_c)),
                "variance": str(cents_to_decimal(v_c)),
                "variance_pct": variance_pct,
                "tx_count": int(r["tx_count"]),
                "has_budget": bool(r["has_budget"]),
                "has_actuals": bool(r["has_actuals"]),
            }
        )

    return {
        "status": "OK",
        "year_month": year_month,
        "total_budget": str(cents_to_decimal(tot_budget_c)),
        "total_actual": str(cents_to_decimal(tot_actual_c)),
        "total_variance": str(cents_to_decimal(tot_budget_c - tot_actual_c)),
        "rows": items,
    }


def get_cash_bridge(warehouse: StarWarehouse) -> list[dict[str, Any]]:
    with warehouse.lock:
        rows = warehouse.conn.execute("SELECT * FROM v_cash_bridge").fetchall()
    return [
        {
            "account_id": r["account_id"],
            "iban": r["iban"],
            "currency": r["currency"],
            "source_format": r["source_format"],
            "opening_balance": str(cents_to_decimal(int(r["opening_balance_cents"]))),
            "total_inflows": str(cents_to_decimal(int(r["total_inflows_cents"]))),
            "total_outflows": str(cents_to_decimal(int(r["total_outflows_cents"]))),
            "transfer_inflows": str(cents_to_decimal(int(r["transfer_inflows_cents"]))),
            "transfer_outflows": str(cents_to_decimal(int(r["transfer_outflows_cents"]))),
            "computed_closing": str(cents_to_decimal(int(r["computed_closing_cents"]))),
            "reported_closing": str(cents_to_decimal(int(r["reported_closing_cents"]))),
            "balance_diff": str(cents_to_decimal(int(r["balance_diff_cents"]))),
            "checksum_verified": bool(r["checksum_verified"]),
        }
        for r in rows
    ]


def list_unreconciled_bridges(warehouse: StarWarehouse) -> list[dict[str, Any]]:
    with warehouse.lock:
        rows = warehouse.conn.execute(
            """
            SELECT * FROM fact_reconciliation_bridges
            WHERE status NOT IN (
                'MATCHED', 'MATCHED_ALIAS', 'MATCHED_BATCH_1_TO_N',
                'MATCHED_INSTALLMENTS_N_TO_1', 'RECON_OPT_OUT_CASH', 'INTERNAL_TRANSFER'
            )
            ORDER BY ABS(delta_amount_cents) DESC, bridge_id
            """
        ).fetchall()
    return [
        {
            "bridge_id": r["bridge_id"],
            "status": r["status"],
            "ledger_entry_ids": json.loads(r["ledger_entry_ids_json"]),
            "bank_txn_ids": json.loads(r["bank_txn_ids_json"]),
            "ledger_amount": str(cents_to_decimal(int(r["ledger_amount_cents"]))),
            "bank_amount": str(cents_to_decimal(int(r["bank_amount_cents"]))),
            "delta_amount": str(cents_to_decimal(int(r["delta_amount_cents"]))),
            "currency": r["currency"],
            "period_ym": r["period_ym"],
            "rule_applied": r["rule_applied"],
            "notes": r["notes"],
        }
        for r in rows
    ]


def list_all_bridges(warehouse: StarWarehouse) -> list[dict[str, Any]]:
    with warehouse.lock:
        rows = warehouse.conn.execute(
            "SELECT * FROM fact_reconciliation_bridges ORDER BY bridge_id"
        ).fetchall()
    return [
        {
            "bridge_id": r["bridge_id"],
            "status": r["status"],
            "ledger_entry_ids": json.loads(r["ledger_entry_ids_json"]),
            "bank_txn_ids": json.loads(r["bank_txn_ids_json"]),
            "ledger_amount": str(cents_to_decimal(int(r["ledger_amount_cents"]))),
            "bank_amount": str(cents_to_decimal(int(r["bank_amount_cents"]))),
            "delta_amount": str(cents_to_decimal(int(r["delta_amount_cents"]))),
            "currency": r["currency"],
            "period_ym": r["period_ym"],
            "rule_applied": r["rule_applied"],
            "notes": r["notes"],
        }
        for r in rows
    ]


def verify_duckdb_parquet_parity(
    warehouse: StarWarehouse,
    parquet_dir: Path | str,
) -> dict[str, Any]:
    """Verify cent-level parity between SQLite semantic views and DuckDB over exported Parquet files."""
    pq_dir = Path(parquet_dir)
    sqlite_bva = get_budget_vs_actual(warehouse)
    sqlite_kpis = get_executive_kpis(warehouse)

    con = duckdb.connect(":memory:")
    try:
        pq_ledger = (pq_dir / "fact_ledger_entries.parquet").as_posix()
        pq_budget = (pq_dir / "fact_budget_monthly.parquet").as_posix()
        pq_bank = (pq_dir / "fact_bank_movements.parquet").as_posix()

        duck_bva = con.execute(
            f"""
            WITH actual_m AS (
                SELECT
                    period_ym AS year_month,
                    department_id,
                    currency,
                    SUM(-amount_cents) AS actual_spend_cents
                FROM read_parquet('{pq_ledger}')
                WHERE classification != 'INTERNAL_TRANSFER'
                  AND is_sentinel = 0
                  AND amount_cents < 0
                  AND doc_type IN ('INVOICE', 'EXPENSE')
                GROUP BY period_ym, department_id, currency
            ),
            budget_m AS (
                SELECT year_month, department_id, currency, budget_cents
                FROM read_parquet('{pq_budget}')
            )
            SELECT
                COALESCE(SUM(COALESCE(b.budget_cents, 0)), 0) AS total_budget_cents,
                COALESCE(SUM(COALESCE(a.actual_spend_cents, 0)), 0) AS total_actual_cents
            FROM budget_m b
            FULL OUTER JOIN actual_m a
                ON b.year_month = a.year_month
               AND b.department_id = a.department_id
               AND b.currency = a.currency
            """
        ).fetchone()

        duck_bank = con.execute(
            f"""
            SELECT
                COALESCE(SUM(CASE WHEN classification != 'INTERNAL_TRANSFER' AND amount_cents > 0 THEN amount_cents ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN classification != 'INTERNAL_TRANSFER' AND amount_cents < 0 THEN -amount_cents ELSE 0 END), 0)
            FROM read_parquet('{pq_bank}')
            """
        ).fetchone()
    finally:
        con.close()

    duck_budget = str(cents_to_decimal(int(duck_bva[0]))) if duck_bva else "0.00"
    duck_actual = str(cents_to_decimal(int(duck_bva[1]))) if duck_bva else "0.00"
    duck_inflows = str(cents_to_decimal(int(duck_bank[0]))) if duck_bank else "0.00"
    duck_outflows = str(cents_to_decimal(int(duck_bank[1]))) if duck_bank else "0.00"

    sqlite_budget = sqlite_bva.get("total_budget", "0.00") if sqlite_bva["status"] == "OK" else "0.00"
    sqlite_actual = sqlite_bva.get("total_actual", "0.00") if sqlite_bva["status"] == "OK" else "0.00"
    sqlite_inflows = (
        sqlite_kpis["summary"]["operating_inflows"] if sqlite_kpis["status"] == "OK" else "0.00"
    )
    sqlite_outflows = (
        sqlite_kpis["summary"]["operating_outflows"] if sqlite_kpis["status"] == "OK" else "0.00"
    )

    parity_ok = (
        Decimal(duck_budget) == Decimal(sqlite_budget)
        and Decimal(duck_actual) == Decimal(sqlite_actual)
        and Decimal(duck_inflows) == Decimal(sqlite_inflows)
        and Decimal(duck_outflows) == Decimal(sqlite_outflows)
    )

    return {
        "parity_ok": parity_ok,
        "sqlite": {
            "total_budget": sqlite_budget,
            "total_actual": sqlite_actual,
            "operating_inflows": sqlite_inflows,
            "operating_outflows": sqlite_outflows,
        },
        "duckdb_parquet": {
            "total_budget": duck_budget,
            "total_actual": duck_actual,
            "operating_inflows": duck_inflows,
            "operating_outflows": duck_outflows,
        },
    }
