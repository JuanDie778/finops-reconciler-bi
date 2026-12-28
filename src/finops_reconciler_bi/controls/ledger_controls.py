"""Vectorized FinOps ledger controls C1-C8 (zero iterrows, exact Decimal PO boundary math)."""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pandas as pd

from finops_reconciler_bi.domain.models import ControlFinding, LedgerEntry, ReconBridge
from finops_reconciler_bi.domain.money import cents_to_decimal, quantize_cents


def _entries_to_dataframe(entries: list[LedgerEntry]) -> pd.DataFrame:
    if not entries:
        return pd.DataFrame(
            columns=[
                "entry_id",
                "doc_type",
                "booking_date",
                "due_date",
                "payment_date",
                "period_ym",
                "amount_cents",
                "abs_amount_cents",
                "currency",
                "po_number",
                "po_amount_cents",
                "invoice_ref",
                "vendor_key",
                "vendor_group",
                "department_name",
                "classification",
                "is_sentinel",
            ]
        )
    rows = [
        {
            "entry_id": e.entry_id,
            "doc_type": e.doc_type,
            "booking_date": pd.Timestamp(e.booking_date),
            "due_date": pd.Timestamp(e.due_date) if e.due_date else pd.NaT,
            "payment_date": pd.Timestamp(e.payment_date) if e.payment_date else pd.NaT,
            "period_ym": e.period_ym,
            "amount_cents": int(e.amount_cents),
            "abs_amount_cents": abs(int(e.amount_cents)),
            "currency": e.currency,
            "po_number": e.po_number,
            "po_amount_cents": int((e.po_amount * Decimal("100")).to_integral_exact())
            if e.po_amount is not None
            else -1,
            "invoice_ref": e.invoice_ref,
            "vendor_key": e.vendor_key,
            "vendor_group": e.vendor_group,
            "department_name": e.department_name,
            "classification": e.classification,
            "is_sentinel": bool(e.is_sentinel),
        }
        for e in entries
    ]
    return pd.DataFrame(rows)


def run_ledger_controls(
    entries: list[LedgerEntry],
    bridges: list[ReconBridge] | None = None,
    *,
    po_tolerance_pct: Decimal = Decimal("0.001"),
    split_threshold_cents: int = 1_000_000,  # 10,000.00 EUR
    use_decimal_po_tolerance: bool = True,
) -> list[ControlFinding]:
    """Execute C1-C8 controls 100% vectorized (zero iterrows)."""
    findings: list[ControlFinding] = []
    seq = 0

    def _emit(
        rule_id: str,
        severity: str,
        entity_id: str,
        vendor_key: str,
        dept: str,
        period_ym: str,
        amount: Decimal,
        currency: str,
        recovery: Decimal,
        detail: str,
        *,
        is_sentinel: bool = False,
    ) -> None:
        nonlocal seq
        seq += 1
        findings.append(
            ControlFinding(
                finding_id=f"ctl-{seq:05d}",
                rule_id=rule_id,
                severity=severity,  # type: ignore[arg-type]
                category="LEDGER_CONTROL",
                entity_id=entity_id,
                vendor_key=vendor_key,
                department_name=dept,
                period_ym=period_ym,
                amount=quantize_cents(amount),
                currency=currency,
                potential_recovery=quantize_cents(recovery),
                is_sentinel=is_sentinel,
                detail=detail,
            )
        )

    df = _entries_to_dataframe(entries)
    if not df.empty:
        op_df = df[df["classification"] != "INTERNAL_TRANSFER"].copy()

        # C1: Exact duplicate ledger entries by (vendor_group, amount_cents, booking_date, doc_type) or (vendor_group, invoice_ref, doc_type)
        dup_mask_date = op_df.duplicated(
            subset=["vendor_group", "amount_cents", "booking_date", "doc_type"], keep="first"
        )
        non_empty_inv = op_df["invoice_ref"].str.len() > 0
        dup_mask_inv = non_empty_inv & op_df.duplicated(
            subset=["vendor_group", "invoice_ref", "doc_type"], keep="first"
        )
        c1_df = op_df[dup_mask_date | dup_mask_inv]
        for rec in c1_df.to_dict("records"):
            amt = cents_to_decimal(int(rec["abs_amount_cents"]))
            _emit(
                "C1_DUPLICATE_ENTRY",
                "HIGH",
                str(rec["entry_id"]),
                str(rec["vendor_key"]),
                str(rec["department_name"]),
                str(rec["period_ym"]),
                amt,
                str(rec["currency"]),
                amt,
                f"Posible duplicado exacto en libro ERP (vendor={rec['vendor_group']}, ref={rec['invoice_ref'] or 'N/A'}).",
            )

        # C2: Split payments (3+ same-day outflows < threshold summing >= threshold)
        outflows = op_df[(op_df["amount_cents"] < 0) & (~op_df["is_sentinel"])]
        below_thresh = outflows[outflows["abs_amount_cents"] < split_threshold_cents]
        if not below_thresh.empty:
            grouped = (
                below_thresh.groupby(["vendor_group", "booking_date", "currency"], as_index=False)
                .agg(
                    cnt=("entry_id", "count"),
                    n_unique_amts=("abs_amount_cents", "nunique"),
                    total_cents=("abs_amount_cents", "sum"),
                    first_id=("entry_id", "first"),
                    dept=("department_name", "first"),
                    period=("period_ym", "first"),
                )
            )
            c2_hits = grouped[
                (grouped["cnt"] >= 3)
                & (grouped["total_cents"] >= split_threshold_cents)
                & (grouped["n_unique_amts"] >= 2)
            ]
            for rec in c2_hits.to_dict("records"):
                tot = cents_to_decimal(int(rec["total_cents"]))
                _emit(
                    "C2_SPLIT_PAYMENT",
                    "HIGH",
                    str(rec["first_id"]),
                    str(rec["vendor_group"]),
                    str(rec["dept"]),
                    str(rec["period"]),
                    tot,
                    str(rec["currency"]),
                    Decimal("0.00"),
                    f"Fraccionamiento detectado: {rec['cnt']} pagos < {cents_to_decimal(split_threshold_cents)} suman {tot}.",
                )

        # C3: Invoice <= PO * (1 + po_tolerance_pct) using exact Decimal boundary math
        entry_by_id = {e.entry_id: e for e in entries}
        po_df = op_df[(op_df["po_amount_cents"] > 0) & (op_df["doc_type"] == "INVOICE")]
        for rec in po_df.to_dict("records"):
            eid = str(rec["entry_id"])
            entry_obj = entry_by_id[eid]
            assert entry_obj.po_amount is not None
            inv_abs = abs(entry_obj.amount)
            po_abs = abs(entry_obj.po_amount)
            if use_decimal_po_tolerance:
                # Exact Decimal: 1000.00 * 1.001 == 1001.000 -> 1001.00 passes!
                allowed = po_abs * (Decimal("1") + po_tolerance_pct)
                exceeds = inv_abs > allowed
            else:
                # Mutated IEEE-754 float mode (only used by selftest to verify mutation catches float bug)
                allowed_f = float(str(po_abs)) * (1.0 + float(str(po_tolerance_pct)))
                exceeds = float(str(inv_abs)) > allowed_f
                allowed = quantize_cents(po_abs * (Decimal("1") + po_tolerance_pct))

            if exceeds:
                excess = quantize_cents(inv_abs - po_abs)
                _emit(
                    "C3_INVOICE_EXCEEDS_PO",
                    "HIGH",
                    eid,
                    entry_obj.vendor_key,
                    entry_obj.department_name,
                    entry_obj.period_ym,
                    inv_abs,
                    entry_obj.currency,
                    max(Decimal("0.00"), excess),
                    f"Factura {inv_abs} supera pedido {entry_obj.po_number or 'PO'} ({po_abs}) con limite {allowed}.",
                )

        # C4: Total payments linked to an invoice_ref exceed the invoice amount
        inv_rows = op_df[(op_df["doc_type"] == "INVOICE") & (op_df["invoice_ref"].str.len() > 0)]
        pay_rows = op_df[(op_df["doc_type"] == "PAYMENT") & (op_df["invoice_ref"].str.len() > 0)]
        if not inv_rows.empty and not pay_rows.empty:
            inv_agg = inv_rows.groupby("invoice_ref", as_index=False).agg(
                inv_cents=("abs_amount_cents", "sum"),
                vendor_key=("vendor_key", "first"),
                dept=("department_name", "first"),
                period=("period_ym", "first"),
                currency=("currency", "first"),
            )
            pay_agg = pay_rows.groupby("invoice_ref", as_index=False).agg(
                pay_cents=("abs_amount_cents", "sum"),
                first_pay_id=("entry_id", "first"),
            )
            merged = pay_agg.merge(inv_agg, on="invoice_ref", how="inner")
            overpaid = merged[merged["pay_cents"] > merged["inv_cents"] + 1]
            for rec in overpaid.to_dict("records"):
                over_amt = cents_to_decimal(int(rec["pay_cents"]) - int(rec["inv_cents"]))
                _emit(
                    "C4_PAYMENT_EXCEEDS_INVOICE",
                    "HIGH",
                    str(rec["first_pay_id"]),
                    str(rec["vendor_key"]),
                    str(rec["dept"]),
                    str(rec["period"]),
                    cents_to_decimal(int(rec["pay_cents"])),
                    str(rec["currency"]),
                    over_amt,
                    f"Pagos acumulados sobre {rec['invoice_ref']} superan la factura en {over_amt}.",
                )

        # C6: Statistical outlier (vectorized robust Z-score > 3 sigma + IQR fence)
        non_sent = op_df[(op_df["abs_amount_cents"] > 0) & (~op_df["is_sentinel"])].copy()
        if len(non_sent) >= 8:
            vals = non_sent["abs_amount_cents"].to_numpy(dtype=np.float64) / 100.0
            log_vals = np.log10(np.maximum(vals, 1.0))
            med = float(np.median(log_vals))
            mad = float(np.median(np.abs(log_vals - med)))
            sigma = 1.4826 * mad if mad > 0 else float(np.std(log_vals))
            q1, q3 = float(np.percentile(vals, 25)), float(np.percentile(vals, 75))
            iqr_fence = q3 + 3.0 * (q3 - q1)
            if sigma > 0:
                z_scores = (log_vals - med) / sigma
                outlier_mask = (z_scores > 3.0) & (vals > iqr_fence) & (vals >= 5000.0)
                for rec in non_sent[outlier_mask].to_dict("records"):
                    amt = cents_to_decimal(int(rec["abs_amount_cents"]))
                    _emit(
                        "C6_STATISTICAL_OUTLIER",
                        "MEDIUM",
                        str(rec["entry_id"]),
                        str(rec["vendor_key"]),
                        str(rec["department_name"]),
                        str(rec["period_ym"]),
                        amt,
                        str(rec["currency"]),
                        Decimal("0.00"),
                        f"Outlier estadistico (>3 sigma logaritmico y >Q3+3*IQR) por {amt} {rec['currency']}.",
                    )

        # C7: Late payments (payment_date > due_date)
        late_mask = op_df["due_date"].notna() & op_df["payment_date"].notna() & (op_df["payment_date"] > op_df["due_date"])
        for rec in op_df[late_mask].to_dict("records"):
            delay = int((rec["payment_date"] - rec["due_date"]).days)
            amt = cents_to_decimal(int(rec["abs_amount_cents"]))
            _emit(
                "C7_LATE_PAYMENT",
                "LOW",
                str(rec["entry_id"]),
                str(rec["vendor_key"]),
                str(rec["department_name"]),
                str(rec["period_ym"]),
                amt,
                str(rec["currency"]),
                Decimal("0.00"),
                f"Pago efectuado con {delay} dias de retraso respecto a vencimiento.",
            )

        # C8: Sentinel placeholder or unassigned department on material spend
        c8_mask = op_df["is_sentinel"] | (
            (op_df["department_name"].str.upper() == "UNASSIGNED") & (op_df["abs_amount_cents"] >= 100_000)
        )
        for rec in op_df[c8_mask].to_dict("records"):
            amt = cents_to_decimal(int(rec["abs_amount_cents"]))
            is_sent = bool(rec["is_sentinel"])
            _emit(
                "C8_SENTINEL_OR_UNASSIGNED",
                "HIGH" if is_sent else "LOW",
                str(rec["entry_id"]),
                str(rec["vendor_key"]),
                str(rec["department_name"]),
                str(rec["period_ym"]),
                amt,
                str(rec["currency"]),
                Decimal("0.00"),
                "Importe centinela (>=99,999,999) excluido de KPIs."
                if is_sent
                else "Gasto material sin departamento asignado (UNASSIGNED).",
                is_sentinel=is_sent,
            )

    # C5: Wrong payee surfaced from 3-way reconciliation bridges
    if bridges:
        for br in bridges:
            if br.status == "WRONG_PAYEE":
                _emit(
                    "C5_WRONG_PAYEE",
                    "HIGH",
                    br.bridge_id,
                    "MISMATCH",
                    "Treasury",
                    br.period_ym,
                    abs(br.bank_amount or br.ledger_amount),
                    br.currency,
                    abs(br.bank_amount or br.ledger_amount),
                    br.notes,
                )

    return findings
