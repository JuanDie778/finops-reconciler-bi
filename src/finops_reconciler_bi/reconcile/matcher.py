"""Deterministic 3-way reconciliation matcher (1:1 sign-aware, aliases, 1:N SEPA batches, N:1 installments)."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from itertools import combinations

from finops_reconciler_bi.domain.models import (
    CanonicalBankTxn,
    LedgerEntry,
    ReconBridge,
    ReconStatus,
)
from finops_reconciler_bi.domain.money import quantize_cents
from finops_reconciler_bi.domain.vendor_norm import vendor_similarity_match
from finops_reconciler_bi.reconcile.classifications import (
    classify_cash_entries,
    detect_internal_transfers,
    mark_internal_transfer_ledger_entries,
)


def _recon_tolerance(
    ledger_amount: Decimal,
    tolerance_pct: Decimal,
    tolerance_min: Decimal,
) -> Decimal:
    return max(quantize_cents(abs(ledger_amount) * tolerance_pct), tolerance_min)


def _same_sign(a: Decimal, b: Decimal) -> bool:
    return (a >= Decimal("0.00") and b >= Decimal("0.00")) or (
        a < Decimal("0.00") and b < Decimal("0.00")
    )


def _norm_refs(entry: LedgerEntry) -> set[str]:
    return {r.strip().upper() for r in (entry.payment_ref, entry.invoice_ref) if r.strip()}


def _bank_refs(txn: CanonicalBankTxn) -> set[str]:
    refs: set[str] = set()
    for raw in (txn.bank_ref, txn.end_to_end_id):
        cleaned = raw.strip().upper()
        if not cleaned:
            continue
        refs.add(cleaned)
        if " | " in cleaned:
            for part in cleaned.split(" | "):
                token = part.strip()
                if token:
                    refs.add(token)
    return refs


def _find_subset_sum_ledger(
    candidates: list[LedgerEntry],
    target_amount: Decimal,
    tolerance: Decimal,
    *,
    min_size: int = 2,
    max_size: int = 8,
) -> list[LedgerEntry] | None:
    """Bounded deterministic subset-sum search for 1-to-N SEPA batch settlement."""
    pool = candidates[:16]
    upper = min(max_size, len(pool))
    for size in range(min_size, upper + 1):
        for combo in combinations(pool, size):
            total = sum((item.amount for item in combo), Decimal("0.00"))
            if abs(total - target_amount) <= tolerance:
                return list(combo)
    return None


def _find_subset_sum_bank(
    candidates: list[CanonicalBankTxn],
    target_amount: Decimal,
    tolerance: Decimal,
    *,
    min_size: int = 2,
    max_size: int = 4,
) -> list[CanonicalBankTxn] | None:
    """Bounded deterministic subset-sum search for N-to-1 installment settlement."""
    pool = candidates[:12]
    upper = min(max_size, len(pool))
    for size in range(min_size, upper + 1):
        for combo in combinations(pool, size):
            total = sum((item.amount for item in combo), Decimal("0.00"))
            if abs(total - target_amount) <= tolerance:
                return list(combo)
    return None


def reconcile_ledger_and_bank(
    ledger_entries: list[LedgerEntry],
    bank_txns: list[CanonicalBankTxn],
    *,
    recon_tolerance_pct: Decimal = Decimal("0.005"),
    recon_tolerance_min: Decimal = Decimal("0.01"),
    recon_window_days: int = 5,
    transfer_window_days: int = 2,
    sign_aware: bool = True,
    exclude_internal_transfers: bool = True,
    opt_out_cash: bool = True,
    alias_map: dict[str, str] | None = None,
) -> tuple[list[LedgerEntry], list[CanonicalBankTxn], list[ReconBridge]]:
    """Run deterministic 3-way reconciliation and return classified entries, txns, and ReconBridges."""
    # Pre-classifications (D3 cash opt-out, D23/D39 internal transfers)
    classified_txns, transfer_pairs = detect_internal_transfers(
        bank_txns,
        window_days=transfer_window_days,
        enable_transfer_detection=exclude_internal_transfers,
    )
    classified_entries = classify_cash_entries(ledger_entries, opt_out_cash=opt_out_cash)
    classified_entries = mark_internal_transfer_ledger_entries(
        classified_entries,
        classified_txns,
        enable_transfer_detection=exclude_internal_transfers,
    )

    bridges: list[ReconBridge] = []
    bridge_seq = 0

    def _add_bridge(
        status: ReconStatus,
        l_ids: list[str],
        b_ids: list[str],
        l_amt: Decimal,
        b_amt: Decimal,
        currency: str,
        period_ym: str,
        rule: str,
        notes: str,
    ) -> None:
        nonlocal bridge_seq
        bridge_seq += 1
        bridges.append(
            ReconBridge(
                bridge_id=f"br-{bridge_seq:05d}",
                status=status,
                ledger_entry_ids=l_ids,
                bank_txn_ids=b_ids,
                ledger_amount=quantize_cents(l_amt),
                bank_amount=quantize_cents(b_amt),
                delta_amount=quantize_cents(l_amt - b_amt),
                currency=currency,
                period_ym=period_ym,
                rule_applied=rule,
                notes=notes,
            )
        )

    matched_ledger: set[str] = set()
    matched_bank: set[str] = set()

    # Pre-step A: Cash opt-out entries (D3)
    for entry in classified_entries:
        if entry.classification == "RECON_OPT_OUT_CASH":
            matched_ledger.add(entry.entry_id)
            _add_bridge(
                "RECON_OPT_OUT_CASH",
                [entry.entry_id],
                [],
                entry.amount,
                Decimal("0.00"),
                entry.currency,
                entry.period_ym,
                "D3_cash_opt_out",
                "Gasto pagado en efectivo/caja chica: computa en gasto operativo sin exigir apunte bancario.",
            )

    # Pre-step B: Internal own-account transfers (D23/D39)
    txn_by_id = {t.txn_id: t for t in classified_txns}
    for pair_id, debit_id, credit_id in transfer_pairs:
        deb = txn_by_id[debit_id]
        cred = txn_by_id[credit_id]
        matched_bank.add(debit_id)
        matched_bank.add(credit_id)
        linked_ledger = [
            e.entry_id
            for e in classified_entries
            if e.classification == "INTERNAL_TRANSFER"
            and e.entry_id not in matched_ledger
            and (bool(_norm_refs(e) & (_bank_refs(deb) | _bank_refs(cred))) or abs(e.amount) == abs(deb.amount))
        ]
        for lid in linked_ledger:
            matched_ledger.add(lid)
        _add_bridge(
            "INTERNAL_TRANSFER",
            linked_ledger,
            [debit_id, credit_id],
            Decimal("0.00"),
            Decimal("0.00"),
            deb.currency,
            deb.period_ym,
            "D23_internal_transfer_pair",
            f"Traspaso propio {pair_id} ({deb.account_id} -> {cred.account_id}, {abs(deb.amount)} {deb.currency}); excluido de ingresos/gastos.",
        )

    # Any remaining ledger entries marked INTERNAL_TRANSFER
    for entry in classified_entries:
        if entry.classification == "INTERNAL_TRANSFER" and entry.entry_id not in matched_ledger:
            matched_ledger.add(entry.entry_id)
            _add_bridge(
                "INTERNAL_TRANSFER",
                [entry.entry_id],
                [],
                Decimal("0.00"),
                Decimal("0.00"),
                entry.currency,
                entry.period_ym,
                "D23_internal_transfer_ledger",
                "Movimiento interno excluido de ingresos y gastos operativos.",
            )

    # Pre-step C: Flag exact duplicate ledger entries when only fewer bank txns exist
    dup_buckets: dict[tuple[str, int, str], list[LedgerEntry]] = defaultdict(list)
    for entry in classified_entries:
        if entry.entry_id in matched_ledger:
            continue
        key_ref = entry.invoice_ref.strip().upper() or entry.booking_date.isoformat()
        dup_buckets[(entry.vendor_group, entry.amount_cents, key_ref)].append(entry)

    for (_vgrp, amt_cents, _ref), group in dup_buckets.items():
        if len(group) <= 1:
            continue
        # Count matching bank txns with same signed amount & currency
        avail_bank = [
            t
            for t in classified_txns
            if t.txn_id not in matched_bank and t.amount_cents == amt_cents and t.currency == group[0].currency
        ]
        keep_count = max(1, len(avail_bank))
        if len(group) > keep_count:
            for extra in group[keep_count:]:
                matched_ledger.add(extra.entry_id)
                _add_bridge(
                    "DUPLICATE",
                    [extra.entry_id],
                    [],
                    extra.amount,
                    Decimal("0.00"),
                    extra.currency,
                    extra.period_ym,
                    "priority_duplicate_ledger",
                    f"Asiento duplicado detectado en ERP respecto a {group[0].entry_id}.",
                )

    # Step 1: Exact Reference + Sign-aware 1:1 matching
    for entry in classified_entries:
        if entry.entry_id in matched_ledger:
            continue
        e_refs = _norm_refs(entry)
        if not e_refs:
            continue
        tol = _recon_tolerance(entry.amount, recon_tolerance_pct, recon_tolerance_min)
        ref_candidates = [
            t for t in classified_txns if t.txn_id not in matched_bank and bool(e_refs & _bank_refs(t))
        ]
        if not ref_candidates:
            continue
        # Skip if this reference belongs to a SEPA batch of multiple ledger entries
        if len(ref_candidates) == 1:
            cand_refs = _bank_refs(ref_candidates[0])
            same_ref_open_ledgers = [
                le
                for le in classified_entries
                if le.entry_id not in matched_ledger and bool(_norm_refs(le) & cand_refs)
            ]
            if len(same_ref_open_ledgers) > 1:
                continue

        best_txn: CanonicalBankTxn | None = None
        for cand in ref_candidates:
            if cand.currency != entry.currency:
                continue
            if sign_aware and not _same_sign(entry.amount, cand.amount):
                continue
            amt_diff = (
                abs(entry.amount - cand.amount)
                if sign_aware
                else abs(abs(entry.amount) - abs(cand.amount))
            )
            if amt_diff <= tol:
                best_txn = cand
                break

        if best_txn is not None:
            v_ok, via_alias = vendor_similarity_match(
                entry.vendor_raw, best_txn.counterparty_raw, alias_map
            )
            if best_txn.counterparty_raw.strip() and entry.vendor_raw.strip() and not v_ok:
                matched_ledger.add(entry.entry_id)
                matched_bank.add(best_txn.txn_id)
                _add_bridge(
                    "WRONG_PAYEE",
                    [entry.entry_id],
                    [best_txn.txn_id],
                    entry.amount,
                    best_txn.amount,
                    entry.currency,
                    entry.period_ym,
                    "step1_ref_wrong_payee",
                    f"Referencia coincidente pero beneficiario divergente: ERP='{entry.vendor_raw}' vs Banco='{best_txn.counterparty_raw}'.",
                )
                continue

            is_late = entry.due_date is not None and best_txn.booking_date > entry.due_date
            status: ReconStatus = (
                "LATE_PAYMENT" if is_late else ("MATCHED_ALIAS" if via_alias else "MATCHED")
            )
            matched_ledger.add(entry.entry_id)
            matched_bank.add(best_txn.txn_id)
            _add_bridge(
                status,
                [entry.entry_id],
                [best_txn.txn_id],
                entry.amount,
                best_txn.amount,
                entry.currency,
                entry.period_ym,
                "step1_exact_ref_sign_aware" if sign_aware else "step1_exact_ref_unsigned",
                (
                    f"Pago liquidado con retraso ({best_txn.booking_date} > vencimiento {entry.due_date})."
                    if is_late
                    else "Conciliacion exacta por referencia bancaria y signo."
                ),
            )

    # Step 2: Vendor/Alias + Sign-aware + Date Window 1:1 matching
    for entry in classified_entries:
        if entry.entry_id in matched_ledger:
            continue
        tol = _recon_tolerance(entry.amount, recon_tolerance_pct, recon_tolerance_min)
        best_pair: tuple[CanonicalBankTxn, int, bool] | None = None
        for txn in classified_txns:
            if txn.txn_id in matched_bank:
                continue
            if txn.currency != entry.currency:
                continue
            if sign_aware and not _same_sign(entry.amount, txn.amount):
                continue
            amt_diff = (
                abs(entry.amount - txn.amount)
                if sign_aware
                else abs(abs(entry.amount) - abs(txn.amount))
            )
            if amt_diff > tol:
                continue
            day_gap = abs((txn.booking_date - entry.booking_date).days)
            if day_gap > recon_window_days:
                continue
            v_ok, via_alias = vendor_similarity_match(entry.vendor_raw, txn.counterparty_raw, alias_map)
            if not v_ok:
                continue
            if best_pair is None or day_gap < best_pair[1]:
                best_pair = (txn, day_gap, via_alias)

        if best_pair is not None:
            txn, day_gap, via_alias = best_pair
            is_late = entry.due_date is not None and txn.booking_date > entry.due_date
            status = "LATE_PAYMENT" if is_late else ("MATCHED_ALIAS" if via_alias else "MATCHED")
            matched_ledger.add(entry.entry_id)
            matched_bank.add(txn.txn_id)
            _add_bridge(
                status,
                [entry.entry_id],
                [txn.txn_id],
                entry.amount,
                txn.amount,
                entry.currency,
                entry.period_ym,
                "step2_vendor_alias_window",
                f"Emparejado por proveedor/alias (desfase {day_gap} dias): ERP='{entry.vendor_raw}' <-> Banco='{txn.counterparty_raw}'.",
            )

    # Step 3A: SEPA Batch 1-to-N (1 bank txn settles 2..8 open ledger entries)
    for txn in classified_txns:
        if txn.txn_id in matched_bank:
            continue
        b_refs = _bank_refs(txn)
        tol = _recon_tolerance(txn.amount, recon_tolerance_pct, recon_tolerance_min)

        # Priority 3A-1: Explicit batch_ref match (or aggregated multi-TxDtls individual references)
        batch_candidates = [
            e
            for e in classified_entries
            if e.entry_id not in matched_ledger
            and e.currency == txn.currency
            and (not sign_aware or _same_sign(e.amount, txn.amount))
            and (
                (bool(e.batch_ref.strip()) and e.batch_ref.strip().upper() in b_refs)
                or bool(_norm_refs(e) & b_refs)
            )
        ]
        subset = _find_subset_sum_ledger(batch_candidates, txn.amount, tol, min_size=2, max_size=8)

        # Priority 3A-2: Same vendor group within window
        if subset is None:
            vendor_candidates = [
                e
                for e in classified_entries
                if e.entry_id not in matched_ledger
                and e.currency == txn.currency
                and (not sign_aware or _same_sign(e.amount, txn.amount))
                and abs((txn.booking_date - e.booking_date).days) <= recon_window_days
                and vendor_similarity_match(e.vendor_raw, txn.counterparty_raw, alias_map)[0]
            ]
            subset = _find_subset_sum_ledger(vendor_candidates, txn.amount, tol, min_size=2, max_size=8)

        if subset is not None:
            matched_bank.add(txn.txn_id)
            for item in subset:
                matched_ledger.add(item.entry_id)
            l_sum = sum((item.amount for item in subset), Decimal("0.00"))
            _add_bridge(
                "MATCHED_BATCH_1_TO_N",
                [item.entry_id for item in subset],
                [txn.txn_id],
                l_sum,
                txn.amount,
                txn.currency,
                txn.period_ym,
                "step3a_sepa_batch_1_to_n",
                f"Remesa SEPA 1-a-{len(subset)}: un movimiento bancario liquida {len(subset)} facturas.",
            )

    # Step 3B: Installments N-to-1 (2..4 bank txns settle 1 open ledger entry) & Partial Payments
    for entry in classified_entries:
        if entry.entry_id in matched_ledger:
            continue
        tol = _recon_tolerance(entry.amount, recon_tolerance_pct, recon_tolerance_min)
        e_refs = _norm_refs(entry)
        bank_candidates = [
            t
            for t in classified_txns
            if t.txn_id not in matched_bank
            and t.currency == entry.currency
            and (not sign_aware or _same_sign(entry.amount, t.amount))
            and -5 <= (t.booking_date - entry.booking_date).days <= 45
            and (
                bool(e_refs & _bank_refs(t))
                or vendor_similarity_match(entry.vendor_raw, t.counterparty_raw, alias_map)[0]
            )
            and abs(t.amount) < abs(entry.amount)
        ]
        if not bank_candidates:
            continue

        subset_bank = _find_subset_sum_bank(bank_candidates, entry.amount, tol, min_size=2, max_size=4)
        if subset_bank is not None:
            matched_ledger.add(entry.entry_id)
            for t in subset_bank:
                matched_bank.add(t.txn_id)
            b_sum = sum((t.amount for t in subset_bank), Decimal("0.00"))
            _add_bridge(
                "MATCHED_INSTALLMENTS_N_TO_1",
                [entry.entry_id],
                [t.txn_id for t in subset_bank],
                entry.amount,
                b_sum,
                entry.currency,
                entry.period_ym,
                "step3b_installments_n_to_1",
                f"Liquidacion fraccionada {len(subset_bank)}-a-1 completada sin saldo pendiente.",
            )
            continue

        # Partial payment with remaining open balance: prefer explicit ref matches over vendor-only window
        ref_partials = [t for t in bank_candidates if bool(e_refs & _bank_refs(t))]
        partial_candidates = ref_partials or [
            t
            for t in bank_candidates
            if abs((t.booking_date - entry.booking_date).days) <= recon_window_days
        ]
        if partial_candidates:
            b_sum = sum((t.amount for t in partial_candidates), Decimal("0.00"))
            if abs(b_sum) < abs(entry.amount) - tol:
                matched_ledger.add(entry.entry_id)
                for t in partial_candidates:
                    matched_bank.add(t.txn_id)
                _add_bridge(
                    "PARTIAL_PAYMENT",
                    [entry.entry_id],
                    [t.txn_id for t in partial_candidates],
                    entry.amount,
                    b_sum,
                    entry.currency,
                    entry.period_ym,
                    "step3b_partial_payment",
                    f"Pago parcial: liquidado {b_sum} de {entry.amount} {entry.currency} (saldo vivo {entry.amount - b_sum}).",
                )

    # Step 4: Diagnostic exception pairing for remaining open entries (priority: CURRENCY -> AMOUNT -> WRONG_PAYEE)
    for entry in classified_entries:
        if entry.entry_id in matched_ledger:
            continue
        e_refs = _norm_refs(entry)
        if e_refs:
            ref_hits = [
                t for t in classified_txns if t.txn_id not in matched_bank and bool(e_refs & _bank_refs(t))
            ]
            if ref_hits:
                cand = ref_hits[0]
                matched_ledger.add(entry.entry_id)
                matched_bank.add(cand.txn_id)
                if cand.currency != entry.currency:
                    _add_bridge(
                        "CURRENCY_MISMATCH",
                        [entry.entry_id],
                        [cand.txn_id],
                        entry.amount,
                        cand.amount,
                        entry.currency,
                        entry.period_ym,
                        "step4_currency_mismatch",
                        f"Divisa divergente: ERP={entry.currency} vs Banco={cand.currency}.",
                    )
                else:
                    sign_note = (
                        " (signos opuestos bloqueados por proteccion sign-aware)"
                        if not _same_sign(entry.amount, cand.amount)
                        else ""
                    )
                    _add_bridge(
                        "AMOUNT_MISMATCH",
                        [entry.entry_id],
                        [cand.txn_id],
                        entry.amount,
                        cand.amount,
                        entry.currency,
                        entry.period_ym,
                        "step4_amount_or_sign_mismatch",
                        f"Descuadre de importe/signo en referencia {next(iter(e_refs))}: ERP={entry.amount} vs Banco={cand.amount}{sign_note}.",
                    )
                continue

        # Exact signed amount + currency + date window, but different vendor -> WRONG_PAYEE
        wrong_payee_hit = next(
            (
                t
                for t in classified_txns
                if t.txn_id not in matched_bank
                and t.currency == entry.currency
                and t.amount_cents == entry.amount_cents
                and abs((t.booking_date - entry.booking_date).days) <= recon_window_days
                and not vendor_similarity_match(entry.vendor_raw, t.counterparty_raw, alias_map)[0]
            ),
            None,
        )
        if wrong_payee_hit is not None:
            matched_ledger.add(entry.entry_id)
            matched_bank.add(wrong_payee_hit.txn_id)
            _add_bridge(
                "WRONG_PAYEE",
                [entry.entry_id],
                [wrong_payee_hit.txn_id],
                entry.amount,
                wrong_payee_hit.amount,
                entry.currency,
                entry.period_ym,
                "step4_wrong_payee_amount_date",
                f"Mismo importe y fecha pero distinto beneficiario: ERP='{entry.vendor_raw}' vs Banco='{wrong_payee_hit.counterparty_raw}'.",
            )

    # Remaining completely unmatched ledger entries -> MISSING_BANK_TXN
    for entry in classified_entries:
        if entry.entry_id in matched_ledger:
            continue
        _add_bridge(
            "MISSING_BANK_TXN",
            [entry.entry_id],
            [],
            entry.amount,
            Decimal("0.00"),
            entry.currency,
            entry.period_ym,
            "step4_missing_bank_txn",
            f"Asiento ERP {entry.entry_id} sin movimiento bancario correspondiente.",
        )

    # Remaining completely unmatched bank txns -> UNMATCHED_BANK_TXN
    for txn in classified_txns:
        if txn.txn_id in matched_bank:
            continue
        _add_bridge(
            "UNMATCHED_BANK_TXN",
            [],
            [txn.txn_id],
            Decimal("0.00"),
            txn.amount,
            txn.currency,
            txn.period_ym,
            "step4_unmatched_bank_txn",
            f"Movimiento bancario {txn.txn_id} ({txn.counterparty_raw or txn.bank_ref}) sin asiento ERP.",
        )

    return (classified_entries, classified_txns, bridges)
