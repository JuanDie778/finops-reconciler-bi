"""Monthly accounting period close with SHA-256 fingerprint and POST_CLOSE_MUTATION guard (D56)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from finops_reconciler_bi.domain.money import cents_to_decimal


def compute_period_fingerprint(
    period_ym: str,
    ledger_rows: list[dict[str, Any]],
    bank_rows: list[dict[str, Any]],
) -> str:
    """Compute canonical SHA-256 fingerprint over all ledger & bank rows belonging to period_ym."""
    canon_ledger = sorted(
        (
            str(r["entry_id"]),
            str(r["booking_date"]),
            int(r["amount_cents"]),
            str(r["currency"]),
            str(r["vendor_key"]),
            str(r["classification"]),
        )
        for r in ledger_rows
    )
    canon_bank = sorted(
        (
            str(r["txn_id"]),
            str(r["account_id"]),
            str(r["booking_date"]),
            int(r["amount_cents"]),
            str(r["currency"]),
            str(r["classification"]),
        )
        for r in bank_rows
    )
    payload = json.dumps(
        {"period_ym": period_ym, "ledger": canon_ledger, "bank": canon_bank},
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PeriodCloseRecord:
    period_ym: str
    status: str
    closed_by: str
    closed_at: str
    ledger_count: int
    bank_count: int
    total_inflows: Decimal
    total_outflows: Decimal
    net_cash: Decimal
    fingerprint_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_ym": self.period_ym,
            "status": self.status,
            "closed_by": self.closed_by,
            "closed_at": self.closed_at,
            "ledger_count": self.ledger_count,
            "bank_count": self.bank_count,
            "total_inflows": str(self.total_inflows),
            "total_outflows": str(self.total_outflows),
            "net_cash": str(self.net_cash),
            "fingerprint_sha256": self.fingerprint_sha256,
        }


def build_period_close_record(
    period_ym: str,
    ledger_rows: list[dict[str, Any]],
    bank_rows: list[dict[str, Any]],
    *,
    closed_by: str = "controller",
) -> PeriodCloseRecord:
    """Build an immutable monthly close record excluding internal transfers from inflow/outflow totals."""
    op_bank = [r for r in bank_rows if r.get("classification") != "INTERNAL_TRANSFER"]
    inflows_c = sum(int(r["amount_cents"]) for r in op_bank if int(r["amount_cents"]) > 0)
    outflows_c = sum(-int(r["amount_cents"]) for r in op_bank if int(r["amount_cents"]) < 0)
    net_c = inflows_c - outflows_c
    fp = compute_period_fingerprint(period_ym, ledger_rows, bank_rows)
    return PeriodCloseRecord(
        period_ym=period_ym,
        status="CLOSED",
        closed_by=closed_by,
        closed_at=datetime.now(UTC).isoformat(),
        ledger_count=len(ledger_rows),
        bank_count=len(bank_rows),
        total_inflows=cents_to_decimal(inflows_c),
        total_outflows=cents_to_decimal(outflows_c),
        net_cash=cents_to_decimal(net_c),
        fingerprint_sha256=fp,
    )
