"""Pre-reconciliation classifications: cash opt-out (D3) and internal own-account transfers (D23/D39)."""

from __future__ import annotations

from finops_reconciler_bi.domain.models import CanonicalBankTxn, LedgerEntry


def classify_cash_entries(
    entries: list[LedgerEntry],
    *,
    opt_out_cash: bool = True,
) -> list[LedgerEntry]:
    """Mark CASH ledger entries as RECON_OPT_OUT_CASH so they count in BI spend without false bank breaks."""
    updated: list[LedgerEntry] = []
    for entry in entries:
        if opt_out_cash and entry.payment_method == "CASH":
            updated.append(entry.model_copy(update={"classification": "RECON_OPT_OUT_CASH"}))
        else:
            updated.append(entry)
    return updated


def detect_internal_transfers(
    bank_txns: list[CanonicalBankTxn],
    *,
    window_days: int = 2,
    enable_transfer_detection: bool = True,
) -> tuple[list[CanonicalBankTxn], list[tuple[str, str, str]]]:
    """Pair equal-magnitude opposite-sign movements across distinct own accounts within +-window_days.

    Returns:
        (updated_txns, transfer_pairs) where each pair is (transfer_pair_id, debit_txn_id, credit_txn_id).
    """
    if not enable_transfer_detection:
        return (list(bank_txns), [])

    txns = list(bank_txns)
    used_indices: set[int] = set()
    pairs: list[tuple[str, str, str]] = []
    pair_seq = 0

    # Deterministic order: booking_date, account_id, txn_id
    indexed = sorted(
        enumerate(txns),
        key=lambda item: (item[1].booking_date, item[1].account_id, item[1].txn_id),
    )

    for idx_a, txn_a in indexed:
        if idx_a in used_indices or txn_a.amount_cents >= 0:
            continue
        # Search for matching credit in a DIFFERENT own account within +-window_days
        best_match: tuple[int, int] | None = None
        for idx_b, txn_b in indexed:
            if idx_b in used_indices or idx_b == idx_a:
                continue
            if txn_b.amount_cents <= 0:
                continue
            if txn_a.account_id == txn_b.account_id:
                continue
            if txn_a.currency != txn_b.currency:
                continue
            if txn_a.amount_cents != -txn_b.amount_cents:
                continue
            day_gap = abs((txn_b.booking_date - txn_a.booking_date).days)
            if day_gap > window_days:
                continue
            if best_match is None or day_gap < best_match[1]:
                best_match = (idx_b, day_gap)

        if best_match is not None:
            idx_b = best_match[0]
            pair_seq += 1
            pair_id = f"trf-{pair_seq:04d}"
            used_indices.add(idx_a)
            used_indices.add(idx_b)
            txns[idx_a] = txns[idx_a].model_copy(
                update={"classification": "INTERNAL_TRANSFER", "transfer_pair_id": pair_id}
            )
            txns[idx_b] = txns[idx_b].model_copy(
                update={"classification": "INTERNAL_TRANSFER", "transfer_pair_id": pair_id}
            )
            pairs.append((pair_id, txns[idx_a].txn_id, txns[idx_b].txn_id))

    return (txns, pairs)


def mark_internal_transfer_ledger_entries(
    entries: list[LedgerEntry],
    bank_txns: list[CanonicalBankTxn],
    *,
    enable_transfer_detection: bool = True,
) -> list[LedgerEntry]:
    """Flag ledger entries that explicitly reference a detected internal bank transfer."""
    if not enable_transfer_detection:
        return list(entries)

    transfer_refs = {
        ref.strip().upper()
        for t in bank_txns
        if t.classification == "INTERNAL_TRANSFER"
        for ref in (t.bank_ref, t.end_to_end_id)
        if ref.strip()
    }
    updated: list[LedgerEntry] = []
    for entry in entries:
        refs = {r.strip().upper() for r in (entry.payment_ref, entry.invoice_ref) if r.strip()}
        is_trf = (
            entry.vendor_key in ("TRASPASO INTERNO", "INTERNAL TRANSFER", "CUENTA PROPIA")
            or bool(refs & transfer_refs)
        )
        if is_trf:
            updated.append(entry.model_copy(update={"classification": "INTERNAL_TRANSFER"}))
        else:
            updated.append(entry)
    return updated
