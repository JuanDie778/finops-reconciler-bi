"""Sign convention auto-detection and overlap-safe bank transaction deduplication."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal

from finops_reconciler_bi.domain.models import CanonicalBankTxn
from finops_reconciler_bi.domain.money import decimal_to_cents, to_decimal

_DEBIT_TOKENS = {
    "DEBIT",
    "DBIT",
    "DR",
    "D",
    "CARGO",
    "DEBE",
    "OUT",
    "OUTFLOW",
    "WITHDRAWAL",
    "PAYMENT",
    "EXPENSE",
    "1",
}
_CREDIT_TOKENS = {
    "CREDIT",
    "CRDT",
    "CR",
    "C",
    "ABONO",
    "HABER",
    "IN",
    "INFLOW",
    "DEPOSIT",
    "RECEIPT",
    "INCOME",
    "2",
}


def normalize_direction_token(raw: str | None) -> Literal["CREDIT", "DEBIT"] | None:
    """Map multilingual bank direction indicators (SEPA, Norma 43, Spanish/English CSV) to CREDIT/DEBIT."""
    if raw is None:
        return None
    token = str(raw).strip().upper()
    if not token:
        return None
    if token in _DEBIT_TOKENS:
        return "DEBIT"
    if token in _CREDIT_TOKENS:
        return "CREDIT"
    return None


def detect_sign_convention(
    raw_amounts: list[Decimal],
    direction_tokens: list[str | None] | None = None,
    *,
    opening_balance: Decimal | None = None,
    closing_balance: Decimal | None = None,
) -> Literal["signed_standard", "unsigned_with_direction", "inverted_debits_positive"]:
    """Auto-detect the sign convention of a raw bank statement table.

    Conventions:
    - ``signed_standard``: inflows > 0, outflows < 0.
    - ``unsigned_with_direction``: all amounts >= 0 and an explicit DEBIT/CREDIT column sets the sign.
    - ``inverted_debits_positive``: bank exported outflows as positive numbers and inflows as negative
      (detected via opening/closing balance identity or contradictory direction column).
    """
    if direction_tokens:
        parsed_dirs = [normalize_direction_token(tok) for tok in direction_tokens]
        valid_pairs = [
            (amt, d)
            for amt, d in zip(raw_amounts, parsed_dirs, strict=False)
            if d is not None and amt != Decimal("0.00")
        ]
        if valid_pairs:
            all_non_negative = all(amt >= Decimal("0.00") for amt, _ in valid_pairs)
            has_debit = any(d == "DEBIT" for _, d in valid_pairs)
            has_credit = any(d == "CREDIT" for _, d in valid_pairs)
            if (
                all_non_negative
                and has_debit
                and (has_credit or all(amt > Decimal("0.00") for amt, _ in valid_pairs))
            ):
                return "unsigned_with_direction"
            # Check if debits are positive and credits are negative -> inverted
            inverted_hits = sum(
                1
                for amt, d in valid_pairs
                if (d == "DEBIT" and amt > Decimal("0.00"))
                or (d == "CREDIT" and amt < Decimal("0.00"))
            )
            if inverted_hits == len(valid_pairs):
                return "inverted_debits_positive"
            return "signed_standard"

    if opening_balance is not None and closing_balance is not None:
        net_raw = sum(raw_amounts, Decimal("0.00"))
        if opening_balance + net_raw == closing_balance:
            return "signed_standard"
        if opening_balance - net_raw == closing_balance:
            return "inverted_debits_positive"

    return "signed_standard"


def apply_signed_amount(
    raw_amount: Decimal | int | str,
    *,
    direction_token: str | None = None,
    convention: Literal["signed_standard", "unsigned_with_direction", "inverted_debits_positive"] = "signed_standard",
) -> tuple[Decimal, Literal["CREDIT", "DEBIT"]]:
    """Convert raw bank amount + optional direction indicator into canonical signed amount (+inflow / -outflow)."""
    amt = to_decimal(raw_amount)
    direction = normalize_direction_token(direction_token)

    if convention == "unsigned_with_direction" and direction is not None:
        mag = abs(amt)
        signed = -mag if direction == "DEBIT" else mag
        return (signed, direction)

    if convention == "inverted_debits_positive":
        signed = -amt
        return (signed, "CREDIT" if signed >= Decimal("0.00") else "DEBIT")

    # signed_standard
    if direction is not None and amt > Decimal("0.00") and direction == "DEBIT":
        return (-amt, "DEBIT")
    if direction is not None and amt < Decimal("0.00") and direction == "CREDIT":
        return (abs(amt), "CREDIT")
    return (amt, "CREDIT" if amt >= Decimal("0.00") else "DEBIT")


def make_bank_dedup_key(
    account_id: str,
    booking_date: date,
    amount_cents: int,
    reference: str,
    occurrence_seq: int = 1,
) -> str:
    """Build deterministic idempotent key across overlapping bank statement uploads."""
    norm_acct = account_id.strip().upper()
    norm_ref = " ".join(reference.strip().upper().split())
    payload = f"{norm_acct}|{booking_date.isoformat()}|{amount_cents}|{norm_ref}|{occurrence_seq}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def assign_statement_dedup_keys(txns: list[CanonicalBankTxn]) -> list[CanonicalBankTxn]:
    """Assign within-statement occurrence sequence numbers so identical same-day txns stay distinct
    within one file while overlapping re-uploads across files produce the exact same dedup_key."""
    counters: dict[tuple[str, str, int, str], int] = defaultdict(int)
    updated: list[CanonicalBankTxn] = []
    for txn in txns:
        ref = txn.bank_ref or txn.end_to_end_id or txn.concept[:32] or txn.vendor_key
        norm_ref = " ".join(ref.strip().upper().split())
        sig = (
            txn.account_id.strip().upper(),
            txn.booking_date.isoformat(),
            decimal_to_cents(txn.amount),
            norm_ref,
        )
        counters[sig] += 1
        seq = counters[sig]
        key = make_bank_dedup_key(
            txn.account_id,
            txn.booking_date,
            txn.amount_cents,
            norm_ref,
            occurrence_seq=seq,
        )
        updated.append(txn.model_copy(update={"dedup_key": key}))
    return updated


def deduplicate_bank_transactions(
    batches: list[list[CanonicalBankTxn]],
    *,
    enable_overlap_dedup: bool = True,
) -> tuple[list[CanonicalBankTxn], int]:
    """Merge multiple bank statement batches, removing overlapping duplicates deterministically.

    Returns:
        (unique_txns, duplicates_skipped)
    """
    seen: set[str] = set()
    result: list[CanonicalBankTxn] = []
    skipped = 0

    for batch in batches:
        keyed_batch = assign_statement_dedup_keys(batch)
        for txn in keyed_batch:
            if enable_overlap_dedup and txn.dedup_key in seen:
                skipped += 1
                continue
            seen.add(txn.dedup_key)
            result.append(txn)

    return (result, skipped)
