"""Vectorized public spend audit engine (SA1-SA6) designed for the 7,876+ real City of Chicago payments.

Key design guarantees:
- 100% vectorized pandas/numpy + integer-cents / Decimal totals (zero iterrows, <1s on 7,876 rows).
- Statutory entities (pension/annuity funds) excluded from SA1-SA4 while preserved in SA5-SA6.
- SA6 sentinel/placeholder amounts (>= 99,999,999 USD) excluded from valid spend totals.
- Strictly separates Potential Duplicate Recovery (SA1 + SA2) from Total Value Under Review (SA1-SA5).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd

from finops_reconciler_bi.domain.models import ControlFinding, PublicPaymentRow, QuarantineRow
from finops_reconciler_bi.domain.money import cents_to_decimal, quantize_cents


@dataclass
class SpendAuditSummary:
    total_rows_loaded: int
    quarantine_count: int
    unique_vendors: int
    missing_department_count: int
    missing_department_pct: float
    negative_amount_count: int
    statutory_rows_count: int
    sentinel_rows_count: int
    total_valid_spend: Decimal
    potential_duplicate_recovery: Decimal
    total_value_under_review: Decimal
    rule_counts: dict[str, int]
    findings: list[ControlFinding]
    runtime_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_rows_loaded": self.total_rows_loaded,
            "quarantine_count": self.quarantine_count,
            "unique_vendors": self.unique_vendors,
            "missing_department_count": self.missing_department_count,
            "missing_department_pct": round(self.missing_department_pct, 2),
            "negative_amount_count": self.negative_amount_count,
            "statutory_rows_count": self.statutory_rows_count,
            "sentinel_rows_count": self.sentinel_rows_count,
            "total_valid_spend": str(self.total_valid_spend),
            "potential_duplicate_recovery": str(self.potential_duplicate_recovery),
            "total_value_under_review": str(self.total_value_under_review),
            "rule_counts": dict(self.rule_counts),
            "total_findings": len(self.findings),
            "runtime_ms": round(self.runtime_ms, 2),
        }


def run_public_spend_audit(
    payments: list[PublicPaymentRow],
    quarantine: list[QuarantineRow] | None = None,
    *,
    filter_sentinel_sa6: bool = True,
    exclude_statutory_sa1_sa4: bool = True,
) -> SpendAuditSummary:
    """Run vectorized SA1-SA6 spend audit over real municipal payment rows."""
    t0 = time.perf_counter()
    quarantine_cnt = len(quarantine or [])

    if not payments:
        return SpendAuditSummary(
            total_rows_loaded=0,
            quarantine_count=quarantine_cnt,
            unique_vendors=0,
            missing_department_count=0,
            missing_department_pct=0.0,
            negative_amount_count=0,
            statutory_rows_count=0,
            sentinel_rows_count=0,
            total_valid_spend=Decimal("0.00"),
            potential_duplicate_recovery=Decimal("0.00"),
            total_value_under_review=Decimal("0.00"),
            rule_counts={f"SA{i}": 0 for i in range(1, 7)},
            findings=[],
            runtime_ms=(time.perf_counter() - t0) * 1000.0,
        )

    df = pd.DataFrame(
        [
            {
                "payment_id": p.payment_id,
                "voucher_number": p.voucher_number,
                "amount_cents": int(p.amount_cents),
                "check_date": pd.Timestamp(p.check_date),
                "period_ym": p.check_date.strftime("%Y-%m"),
                "department_name": p.department_name,
                "contract_number": p.contract_number.strip().upper(),
                "vendor_name": p.vendor_name,
                "vendor_key": p.vendor_key,
                "is_statutory": bool(p.is_statutory),
                "is_sentinel": bool(p.is_sentinel),
            }
            for p in payments
        ]
    )

    missing_dept_cnt = int((df["department_name"] == "UNASSIGNED").sum())
    missing_dept_pct = (missing_dept_cnt / len(df)) * 100.0
    neg_cnt = int((df["amount_cents"] < 0).sum())
    statutory_cnt = int(df["is_statutory"].sum())
    sentinel_cnt = int(df["is_sentinel"].sum())

    if filter_sentinel_sa6:
        valid_spend_cents = int(df.loc[~df["is_sentinel"], "amount_cents"].sum())
    else:
        valid_spend_cents = int(df["amount_cents"].sum())

    findings: list[ControlFinding] = []
    seq = 0
    rule_counts: dict[str, int] = {f"SA{i}": 0 for i in range(1, 7)}
    recovery_payment_ids: set[str] = set()
    recovery_total_cents = 0
    review_payment_cents: dict[str, int] = {}

    def _emit(
        rule_id: str,
        severity: str,
        entity_id: str,
        vendor_key: str,
        dept: str,
        period_ym: str,
        amount_cents: int,
        recovery_cents: int,
        detail: str,
        *,
        is_sentinel: bool = False,
    ) -> None:
        nonlocal seq
        seq += 1
        rule_counts[rule_id] += 1
        findings.append(
            ControlFinding(
                finding_id=f"sa-{seq:05d}",
                rule_id=rule_id,
                severity=severity,  # type: ignore[arg-type]
                category="SPEND_AUDIT",
                entity_id=entity_id,
                vendor_key=vendor_key,
                department_name=dept,
                period_ym=period_ym,
                amount=cents_to_decimal(amount_cents),
                currency="USD",
                potential_recovery=cents_to_decimal(recovery_cents),
                is_sentinel=is_sentinel,
                detail=detail,
            )
        )

    # Operational mask for SA1-SA4
    op_mask = ~df["is_sentinel"]
    if exclude_statutory_sa1_sa4:
        op_mask = op_mask & (~df["is_statutory"])
    op_df = df[op_mask].copy()

    # -------------------------------------------------------------------------
    # SA1: Exact Duplicate (>= $1,000, 2+ distinct vouchers same vendor/contract/amount/date)
    # Repeated rows of the SAME voucher on the same day are collapsed once first.
    # -------------------------------------------------------------------------
    sa1_base = op_df[op_df["amount_cents"] >= 100_000].drop_duplicates(
        subset=["vendor_key", "contract_number", "voucher_number", "amount_cents", "check_date"]
    )
    if not sa1_base.empty:
        sa1_grp = (
            sa1_base.groupby(
                ["vendor_key", "contract_number", "amount_cents", "check_date"], as_index=False
            )
            .agg(
                n_vouchers=("voucher_number", "nunique"),
                n_rows=("payment_id", "count"),
                first_pid=("payment_id", "first"),
                dept=("department_name", "first"),
                period=("period_ym", "first"),
                vouchers=("voucher_number", lambda s: ",".join(sorted(set(s))[:4])),
            )
        )
        sa1_hits = sa1_grp[sa1_grp["n_vouchers"] >= 2]
        for rec in sa1_hits.to_dict("records"):
            n_v = int(rec["n_vouchers"])
            amt_c = int(rec["amount_cents"])
            excess_c = (n_v - 1) * amt_c
            pid = str(rec["first_pid"])
            recovery_payment_ids.add(pid)
            recovery_total_cents += excess_c
            review_payment_cents[pid] = max(review_payment_cents.get(pid, 0), excess_c)
            _emit(
                "SA1",
                "HIGH",
                pid,
                str(rec["vendor_key"]),
                str(rec["dept"]),
                str(rec["period"]),
                amt_c,
                excess_c,
                f"Duplicado exacto mismo dia: {n_v} vouchers distintos ({rec['vouchers']}) por {cents_to_decimal(amt_c)} USD.",
            )

    # -------------------------------------------------------------------------
    # SA2: Near-duplicate / re-payment (>= $1,000, same vendor/contract/amount within 1..10 days)
    # Includes same voucher paid on two different dates.
    # -------------------------------------------------------------------------
    sa2_base = (
        op_df[op_df["amount_cents"] >= 100_000]
        .drop_duplicates(
            subset=["vendor_key", "contract_number", "voucher_number", "amount_cents", "check_date"]
        )
        .sort_values(["vendor_key", "contract_number", "amount_cents", "check_date", "payment_id"])
    )
    if not sa2_base.empty:
        grp_keys = ["vendor_key", "contract_number", "amount_cents"]
        sa2_base["prev_date"] = sa2_base.groupby(grp_keys)["check_date"].shift(1)
        sa2_base["prev_voucher"] = sa2_base.groupby(grp_keys)["voucher_number"].shift(1)
        sa2_base["prev_pid"] = sa2_base.groupby(grp_keys)["payment_id"].shift(1)
        sa2_base["day_gap"] = (sa2_base["check_date"] - sa2_base["prev_date"]).dt.days
        sa2_hits = sa2_base[(sa2_base["day_gap"] >= 1) & (sa2_base["day_gap"] <= 10)]
        for rec in sa2_hits.to_dict("records"):
            pid = str(rec["payment_id"])
            amt_c = int(rec["amount_cents"])
            already_counted_in_sa1 = pid in recovery_payment_ids
            if not already_counted_in_sa1:
                recovery_payment_ids.add(pid)
                recovery_total_cents += amt_c
            emitted_recovery_c = 0 if already_counted_in_sa1 else amt_c
            review_payment_cents[pid] = max(review_payment_cents.get(pid, 0), amt_c)
            same_v = rec["voucher_number"] == rec["prev_voucher"]
            dedup_note = " [recuperacion ya contabilizada en SA1]" if already_counted_in_sa1 else ""
            _emit(
                "SA2",
                "HIGH",
                pid,
                str(rec["vendor_key"]),
                str(rec["department_name"]),
                str(rec["period_ym"]),
                amt_c,
                emitted_recovery_c,
                (
                    f"Cuasi-duplicado en {int(rec['day_gap'])} dias "
                    f"({'mismo voucher re-pagado' if same_v else 'voucher distinto'} vs {rec['prev_pid']}){dedup_note}."
                ),
            )

    # -------------------------------------------------------------------------
    # SA3: Split payments / structuring (3..10 DV/no-contract same-day payments < $10,000
    # with distinct amounts summing >= $10,000)
    # -------------------------------------------------------------------------
    no_contract_mask = op_df["contract_number"].isin(["", "DV", "NONE", "N/A"])
    sa3_pool = op_df[
        no_contract_mask & (op_df["amount_cents"] > 0) & (op_df["amount_cents"] < 1_000_000)
    ]
    if not sa3_pool.empty:
        sa3_grp = (
            sa3_pool.groupby(["vendor_key", "check_date"], as_index=False)
            .agg(
                cnt=("payment_id", "count"),
                n_distinct_amts=("amount_cents", "nunique"),
                sum_cents=("amount_cents", "sum"),
                first_pid=("payment_id", "first"),
                dept=("department_name", "first"),
                period=("period_ym", "first"),
            )
        )
        sa3_hits = sa3_grp[
            (sa3_grp["cnt"] >= 3)
            & (sa3_grp["cnt"] <= 10)
            & (sa3_grp["n_distinct_amts"] >= 2)
            & (sa3_grp["sum_cents"] >= 1_000_000)
        ]
        for rec in sa3_hits.to_dict("records"):
            pid = str(rec["first_pid"])
            sum_c = int(rec["sum_cents"])
            review_payment_cents[pid] = max(review_payment_cents.get(pid, 0), sum_c)
            _emit(
                "SA3",
                "MEDIUM",
                pid,
                str(rec["vendor_key"]),
                str(rec["dept"]),
                str(rec["period"]),
                sum_c,
                0,
                f"Posible fraccionamiento DV/sin contrato: {int(rec['cnt'])} pagos <10,000 USD suman {cents_to_decimal(sum_c)} USD.",
            )

    # -------------------------------------------------------------------------
    # SA4: Statistical outlier per vendor (>=10 payments, >=4 MAD-sigma log10, >=10x median, >=$50,000)
    # -------------------------------------------------------------------------
    pos_op = op_df[op_df["amount_cents"] > 0].copy()
    if not pos_op.empty:
        pos_op["amt_usd"] = pos_op["amount_cents"].to_numpy(dtype=np.float64) / 100.0
        pos_op["log_amt"] = np.log10(np.maximum(pos_op["amt_usd"].to_numpy(), 1.0))
        v_stats = pos_op.groupby("vendor_key").agg(
            v_cnt=("amount_cents", "count"),
            v_med_amt=("amt_usd", "median"),
            v_med_log=("log_amt", "median"),
        )
        eligible_vendors = v_stats[v_stats["v_cnt"] >= 10]
        if not eligible_vendors.empty:
            cand = pos_op.merge(eligible_vendors, on="vendor_key", how="inner")
            cand["abs_dev_log"] = np.abs(cand["log_amt"] - cand["v_med_log"])
            mad_by_vendor = cand.groupby("vendor_key")["abs_dev_log"].transform("median")
            # Floor sigma to 0.05 log units when vendor has almost constant payments
            sigma_log = np.maximum(1.4826 * mad_by_vendor, 0.05)
            cand["mad_z"] = (cand["log_amt"] - cand["v_med_log"]) / sigma_log
            sa4_hits = cand[
                (cand["mad_z"] >= 4.0)
                & (cand["amt_usd"] >= 10.0 * cand["v_med_amt"])
                & (cand["amount_cents"] >= 5_000_000)
            ]
            for rec in sa4_hits.to_dict("records"):
                pid = str(rec["payment_id"])
                amt_c = int(rec["amount_cents"])
                review_payment_cents[pid] = max(review_payment_cents.get(pid, 0), amt_c)
                _emit(
                    "SA4",
                    "MEDIUM",
                    pid,
                    str(rec["vendor_key"]),
                    str(rec["department_name"]),
                    str(rec["period_ym"]),
                    amt_c,
                    0,
                    (
                        f"Outlier robusto por proveedor: {cents_to_decimal(amt_c)} USD "
                        f"({rec['mad_z']:.1f} MAD-sigma, mediana proveedor {rec['v_med_amt']:.2f} USD)."
                    ),
                )

    # -------------------------------------------------------------------------
    # SA5: Orphan negative reversal (includes statutory vendors, excludes SA6 sentinels)
    # No positive payment of exact equal magnitude for same vendor in preceding 180 days.
    # -------------------------------------------------------------------------
    non_sent_all = df[~df["is_sentinel"]]
    neg_df = non_sent_all[non_sent_all["amount_cents"] < 0].copy()
    pos_df = non_sent_all[non_sent_all["amount_cents"] > 0][
        ["vendor_key", "amount_cents", "check_date"]
    ].copy()
    if not neg_df.empty:
        neg_df["abs_cents"] = -neg_df["amount_cents"]
        if not pos_df.empty:
            joined = neg_df[["payment_id", "vendor_key", "abs_cents", "check_date"]].merge(
                pos_df.rename(
                    columns={"amount_cents": "abs_cents", "check_date": "pos_date"}
                ),
                on=["vendor_key", "abs_cents"],
                how="left",
            )
            joined["gap"] = (joined["check_date"] - joined["pos_date"]).dt.days
            matched_pids = set(
                joined.loc[(joined["gap"] >= 0) & (joined["gap"] <= 180), "payment_id"].tolist()
            )
        else:
            matched_pids = set()

        sa5_hits = neg_df[~neg_df["payment_id"].isin(matched_pids)]
        for rec in sa5_hits.to_dict("records"):
            pid = str(rec["payment_id"])
            abs_c = int(rec["abs_cents"])
            review_payment_cents[pid] = max(review_payment_cents.get(pid, 0), abs_c)
            _emit(
                "SA5",
                "MEDIUM",
                pid,
                str(rec["vendor_key"]),
                str(rec["department_name"]),
                str(rec["period_ym"]),
                int(rec["amount_cents"]),
                0,
                f"Reversion negativa huerfana de {cents_to_decimal(int(rec['amount_cents']))} USD sin pago previo en 180 dias.",
            )

    # -------------------------------------------------------------------------
    # SA6: Sentinel / placeholder amounts (>= $99,999,999.00)
    # -------------------------------------------------------------------------
    sa6_hits = df[df["is_sentinel"]]
    for rec in sa6_hits.to_dict("records"):
        amt_c = int(rec["amount_cents"])
        _emit(
            "SA6",
            "HIGH",
            str(rec["payment_id"]),
            str(rec["vendor_key"]),
            str(rec["department_name"]),
            str(rec["period_ym"]),
            amt_c,
            0,
            f"Importe centinela/placeholder ({cents_to_decimal(amt_c)} USD) excluido automaticamente de KPIs de gasto.",
            is_sentinel=True,
        )

    total_review_cents = sum(review_payment_cents.values())
    runtime_ms = (time.perf_counter() - t0) * 1000.0

    return SpendAuditSummary(
        total_rows_loaded=len(df),
        quarantine_count=quarantine_cnt,
        unique_vendors=int(df["vendor_key"].nunique()),
        missing_department_count=missing_dept_cnt,
        missing_department_pct=missing_dept_pct,
        negative_amount_count=neg_cnt,
        statutory_rows_count=statutory_cnt,
        sentinel_rows_count=sentinel_cnt,
        total_valid_spend=quantize_cents(cents_to_decimal(valid_spend_cents)),
        potential_duplicate_recovery=quantize_cents(cents_to_decimal(recovery_total_cents)),
        total_value_under_review=quantize_cents(cents_to_decimal(total_review_cents)),
        rule_counts=rule_counts,
        findings=findings,
        runtime_ms=runtime_ms,
    )
