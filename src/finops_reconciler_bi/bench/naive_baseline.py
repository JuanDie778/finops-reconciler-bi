"""Realistic ~95-line junior analyst / basic-prompt FinOps script used as empirical baseline.

Works 100% cleanly on clean well-formed CSVs, but exhibits the exact real-world pitfalls
measured in compare.py (float tolerances, silent errors='coerce', naive UTC dates,
unsigned abs matching, own-account transfer inflation, SQL LEFT JOIN budget fan-out,
sentinel pollution, and zero SoD / close immutability).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pandas as pd


def naive_parse_norma43(content: str) -> list[dict[str, Any]]:
    """Read Norma 43 movement lines (22) blindly without checking record 33/88 checksums."""
    txns: list[dict[str, Any]] = []
    for line in content.splitlines():
        if line.startswith("22"):
            sign = -1.0 if line[27:28] == "1" else 1.0
            amt = sign * (int(line[28:42]) / 100.0)
            txns.append({"date": line[10:16], "amount": amt, "ref": line[52:64].strip()})
    return txns


def naive_load_bank_csv(df: pd.DataFrame) -> pd.DataFrame:
    """Typical analyst pandas loader: silent coerce->0.0, UTC .dt.date without local tz, no contract."""
    out = df.copy()
    if "booking_timestamp" in out.columns:
        out["booking_date"] = pd.to_datetime(out["booking_timestamp"], utc=True, errors="coerce").dt.date
    else:
        # Silently creates NaT column on header drift instead of raising schema error
        out["booking_date"] = pd.NaT
    out["amount_num"] = pd.to_numeric(out["amount"], errors="coerce").fillna(0.0)
    out["period_ym"] = pd.to_datetime(out["booking_date"], errors="coerce").dt.strftime("%Y-%m")
    return out


def naive_reconcile(ledger_df: pd.DataFrame, bank_df: pd.DataFrame) -> dict[str, Any]:
    """Match by abs(amount) + exact vendor string, ignoring signs, aliases, 1:N batches, cash & transfers."""
    used_bank: set[int] = set()
    matched = 0
    breaks: list[str] = []

    bank_records = bank_df.to_dict("records")
    for l_rec in ledger_df.to_dict("records"):
        l_amt = abs(float(l_rec["amount"]))
        l_vendor = str(l_rec["vendor_name"]).strip().upper()
        found = False
        for idx, b_rec in enumerate(bank_records):
            if idx in used_bank:
                continue
            b_amt = abs(float(b_rec["amount"]))
            b_vendor = str(b_rec["counterparty"]).strip().upper()
            if abs(l_amt - b_amt) <= 0.01 and (l_vendor == b_vendor or not b_vendor):
                used_bank.add(idx)
                matched += 1
                found = True
                break
        if not found:
            breaks.append(str(l_rec["entry_id"]))

    # Naive operating totals count ALL bank movements including internal transfers!
    inflows = float(bank_df.loc[bank_df["amount"] > 0, "amount"].sum())
    outflows = float((-bank_df.loc[bank_df["amount"] < 0, "amount"]).sum())
    return {
        "matched": matched,
        "breaks": breaks,
        "inflows": round(inflows, 2),
        "outflows": round(outflows, 2),
    }


def naive_merge_overlapping_statements(batches: Iterable[Iterable[Any]]) -> list[Any]:
    """Concatenate uploaded bank statements blindly without overlap deduplication."""
    merged: list[Any] = []
    for batch in batches:
        merged.extend(batch)
    return merged


def naive_po_within_tolerance(invoice_amt: float, po_amt: float, tol_pct: float = 0.001) -> bool:
    """IEEE-754 float boundary check: 1000.0 * 1.001 == 1000.9999999999999 < 1001.0 (false reject!)."""
    return invoice_amt <= po_amt * (1.0 + tol_pct)


def naive_budget_vs_actual(budget_df: pd.DataFrame, ledger_df: pd.DataFrame) -> pd.DataFrame:
    """Classic BI fan-out bug: direct LEFT JOIN of monthly budget onto daily transactions."""
    joined = budget_df.merge(ledger_df, on=["year_month", "department_id"], how="left")
    summary = joined.groupby(["year_month", "department_id"], as_index=False).agg(
        budget_total=("budget_amount", "sum"),  # Multiplies budget N times!
        actual_spend=("amount", lambda s: float((-s[s < 0]).sum())),
        tx_count=("entry_id", "count"),
    )
    return summary


def naive_public_spend_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum public spend directly with float, including $99,999,999 sentinel & statutory rows."""
    df = pd.DataFrame(rows)
    df["amount_num"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0)
    total_spend = float(df["amount_num"].sum())
    dup_mask = df.duplicated(subset=["vendor_name", "amount_num", "check_date"], keep="first")
    return {
        "total_spend": round(total_spend, 2),
        "duplicate_rows_flagged": int(dup_mask.sum()),
    }


def naive_close_and_approve(
    closed_periods: set[str],
    period_ym: str,
    proposer: str,
    approver: str,
) -> dict[str, Any]:
    """Naive workflow: never checks closed_periods and allows proposer == approver."""
    _ = closed_periods, period_ym  # Ignored by naive script
    return {
        "retroactive_write_allowed": True,
        "self_approval_allowed": proposer.strip().lower() == approver.strip().lower(),
    }
