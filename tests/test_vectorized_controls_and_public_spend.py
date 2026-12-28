"""Tests for vectorized C1-C8 ledger controls and SA1-SA6 public spend audit (offline real Chicago fixtures)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from finops_reconciler_bi.controls.ledger_controls import run_ledger_controls
from finops_reconciler_bi.controls.spend_audit import run_public_spend_audit
from finops_reconciler_bi.domain.models import LedgerEntry, PublicPaymentRow
from finops_reconciler_bi.domain.money import decimal_to_cents, quantize_cents
from finops_reconciler_bi.domain.vendor_norm import normalize_vendor_key
from finops_reconciler_bi.ingest.tabular_contract import ingest_public_payments_file

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _mk_entry(
    eid: str,
    bdate: date,
    amt: str,
    vendor: str,
    *,
    doc_type: str = "INVOICE",
    po_amt: str | None = None,
    iref: str = "",
    due: date | None = None,
    pay: date | None = None,
    dept: str = "Operaciones",
) -> LedgerEntry:
    d = quantize_cents(amt)
    vk = normalize_vendor_key(vendor)
    return LedgerEntry(
        entry_id=eid,
        doc_type=doc_type,  # type: ignore[arg-type]
        account_id="ES-A",
        booking_date=bdate,
        due_date=due,
        payment_date=pay,
        amount=d,
        amount_cents=decimal_to_cents(d),
        currency="EUR",
        po_number="PO-X" if po_amt else "",
        po_amount=quantize_cents(po_amt) if po_amt else None,
        invoice_ref=iref,
        vendor_raw=vendor,
        vendor_key=vk,
        vendor_group=vk,
        department_id="OPS",
        department_name=dept,
        is_sentinel=abs(d) >= Decimal("99999999.00"),
    )


def _mk_pub(
    pid: str,
    voucher: str,
    amt: str,
    cdate: date,
    vendor: str,
    *,
    contract: str = "C100",
    statutory: bool = False,
) -> PublicPaymentRow:
    d = quantize_cents(amt)
    return PublicPaymentRow(
        payment_id=pid,
        voucher_number=voucher,
        amount=d,
        amount_cents=decimal_to_cents(d),
        check_date=cdate,
        department_name="OPS",
        contract_number=contract,
        vendor_name=vendor,
        vendor_key=normalize_vendor_key(vendor),
        is_statutory=statutory,
        is_sentinel=abs(d) >= Decimal("99999999.00"),
    )


def test_ledger_controls_c1_through_c8_and_exact_decimal_po_boundary() -> None:
    entries = [
        # C3 exact boundary: 1000.00 * 1.001 == 1001.00 -> MUST PASS
        _mk_entry("PO-OK", date(2026, 3, 1), "-1001.00", "Vendor PO", po_amt="1000.00", iref="INV-PO-OK"),
        # C3 breach: 1001.01 > 1001.00 -> MUST FLAG
        _mk_entry("PO-BAD", date(2026, 3, 2), "-1001.01", "Vendor PO", po_amt="1000.00", iref="INV-PO-BAD"),
        # C1 duplicate
        _mk_entry("DUP-1", date(2026, 3, 3), "-500.00", "Vendor Dup", iref="INV-DUP"),
        _mk_entry("DUP-2", date(2026, 3, 3), "-500.00", "Vendor Dup", iref="INV-DUP"),
        # C2 split payment (3 same-day payments < 10,000 summing 12,000)
        _mk_entry("SPL-1", date(2026, 3, 4), "-3500.00", "Vendor Split"),
        _mk_entry("SPL-2", date(2026, 3, 4), "-4000.00", "Vendor Split"),
        _mk_entry("SPL-3", date(2026, 3, 4), "-4500.00", "Vendor Split"),
        # C4 payment exceeds invoice
        _mk_entry("INV-4", date(2026, 3, 5), "-800.00", "Vendor Pay", doc_type="INVOICE", iref="INV-C4"),
        _mk_entry("PAY-4A", date(2026, 3, 6), "-500.00", "Vendor Pay", doc_type="PAYMENT", iref="INV-C4"),
        _mk_entry("PAY-4B", date(2026, 3, 7), "-400.00", "Vendor Pay", doc_type="PAYMENT", iref="INV-C4"),
        # C7 late payment
        _mk_entry("LATE-1", date(2026, 3, 1), "-200.00", "Vendor Late", due=date(2026, 3, 5), pay=date(2026, 3, 12)),
        # C8 sentinel
        _mk_entry("SENT-1", date(2026, 3, 10), "-99999999.00", "Vendor Sent"),
    ]
    findings = run_ledger_controls(entries, po_tolerance_pct=Decimal("0.001"))
    rules = {f.rule_id for f in findings}
    assert "C1_DUPLICATE_ENTRY" in rules
    assert "C2_SPLIT_PAYMENT" in rules
    assert "C3_INVOICE_EXCEEDS_PO" in rules
    assert "C4_PAYMENT_EXCEEDS_INVOICE" in rules
    assert "C7_LATE_PAYMENT" in rules
    assert "C8_SENTINEL_OR_UNASSIGNED" in rules

    c3_entities = {f.entity_id for f in findings if f.rule_id == "C3_INVOICE_EXCEEDS_PO"}
    assert c3_entities == {"PO-BAD"}  # PO-OK (1001.00) must NOT be flagged!

    # Same-day INVOICE + PAYMENT for same vendor & amount must NOT trigger false C1_DUPLICATE_ENTRY
    same_day_inv_pay = [
        _mk_entry("I-SD", date(2026, 3, 15), "-750.00", "Vendor SameDay", doc_type="INVOICE"),
        _mk_entry("P-SD", date(2026, 3, 15), "-750.00", "Vendor SameDay", doc_type="PAYMENT"),
    ]
    sd_findings = run_ledger_controls(same_day_inv_pay)
    assert not any(f.rule_id == "C1_DUPLICATE_ENTRY" for f in sd_findings)


def test_public_spend_audit_sa1_through_sa6_rules_explicitly() -> None:
    # Empty input edge case
    empty = run_public_spend_audit([])
    assert empty.total_rows_loaded == 0 and empty.total_valid_spend == Decimal("0.00")

    rows: list[PublicPaymentRow] = [
        # SA1: 2 distinct vouchers same day >= $1,000 + 1 repeated line of same voucher (collapsed)
        _mk_pub("A1", "V1", "2500.00", date(2025, 3, 10), "ACME CORP"),
        _mk_pub("A1-LINE2", "V1", "2500.00", date(2025, 3, 10), "ACME CORP"),
        _mk_pub("A2", "V2", "2500.00", date(2025, 3, 10), "ACME CORP"),
        # SA2: same voucher re-paid 4 days later
        _mk_pub("B1", "VB1", "3000.00", date(2025, 3, 1), "BETA SERVICES"),
        _mk_pub("B2", "VB1", "3000.00", date(2025, 3, 5), "BETA SERVICES"),
        # SA3: 3 DV payments < $10,000 distinct amounts summing $13,500
        _mk_pub("C1", "VC1", "4000.00", date(2025, 3, 12), "GAMMA SUPPLY", contract="DV"),
        _mk_pub("C2", "VC2", "4500.00", date(2025, 3, 12), "GAMMA SUPPLY", contract="DV"),
        _mk_pub("C3", "VC3", "5000.00", date(2025, 3, 12), "GAMMA SUPPLY", contract="DV"),
        # SA5: orphan negative reversal vs matched negative reversal within 180 days
        _mk_pub("N-ORPH", "VN1", "-1200.00", date(2025, 4, 1), "ORPHAN VENDOR"),
        _mk_pub("N-POS", "VN2", "1800.00", date(2025, 3, 1), "MATCHED VENDOR"),
        _mk_pub("N-REV", "VN3", "-1800.00", date(2025, 4, 15), "MATCHED VENDOR"),
        # SA6: sentinel >= $99,999,999 excluded from total_valid_spend
        _mk_pub("S6", "VS6", "99999999.00", date(2025, 3, 18), "COOK COUNTY TREASURER", statutory=True),
        # Statutory duplicate must be excluded from SA1
        _mk_pub("ST1", "VST1", "50000.00", date(2025, 3, 18), "NATIONWIDE RETIREMENT SOLUTION", statutory=True),
        _mk_pub("ST2", "VST2", "50000.00", date(2025, 3, 18), "NATIONWIDE RETIREMENT SOLUTION", statutory=True),
    ]
    # SA4: vendor with 10 normal ~$1,000 payments + 1 huge $120,000 outlier
    for idx in range(10):
        rows.append(_mk_pub(f"O-{idx}", f"VO-{idx}", f"{1000 + idx * 10}.00", date(2025, 1, idx + 1), "DELTA BUILDERS"))
    rows.append(_mk_pub("O-BIG", "VO-BIG", "120000.00", date(2025, 2, 1), "DELTA BUILDERS"))

    summary = run_public_spend_audit(rows)
    assert summary.rule_counts["SA1"] == 1
    assert summary.rule_counts["SA2"] == 1
    assert summary.rule_counts["SA3"] == 1
    assert summary.rule_counts["SA4"] == 1
    assert summary.rule_counts["SA5"] == 1  # Only N-ORPH, not N-REV
    assert summary.rule_counts["SA6"] == 1
    assert summary.potential_duplicate_recovery == Decimal("5500.00")  # 2500 (SA1) + 3000 (SA2)
    assert summary.total_value_under_review > summary.potential_duplicate_recovery
    assert summary.total_valid_spend < Decimal("500000.00")  # Excludes 99,999,999 sentinel!

    # Overlap test: payment hitting BOTH SA1 and SA2 (and SA4) must never diverge from SQL/DAX sum
    # and must never double-count in total_value_under_review!
    overlap_rows = [
        _mk_pub("OV-0", "V0", "10000.00", date(2025, 3, 1), "OVERLAP VENDOR"),
        _mk_pub("OV-1", "V1", "10000.00", date(2025, 3, 3), "OVERLAP VENDOR"),
        _mk_pub("OV-2", "V2", "10000.00", date(2025, 3, 3), "OVERLAP VENDOR"),
    ]
    ov_summary = run_public_spend_audit(overlap_rows)
    findings_sa12_sum = sum(
        (f.potential_recovery for f in ov_summary.findings if f.rule_id in ("SA1", "SA2")),
        Decimal("0.00"),
    )
    assert findings_sa12_sum == ov_summary.potential_duplicate_recovery
    assert ov_summary.total_value_under_review == Decimal("10000.00")


def test_real_offline_chicago_fixtures_end_to_end() -> None:
    p1, q1 = ingest_public_payments_file(FIXTURES_DIR / "chicago_sample_offline.csv")
    p2, q2 = ingest_public_payments_file(FIXTURES_DIR / "chicago_socrata_live_20.json")
    summary = run_public_spend_audit(p1 + p2, q1 + q2)
    assert summary.total_rows_loaded == len(p1) + len(p2)
    assert summary.quarantine_count == 10
    assert summary.sentinel_rows_count == 1
    assert summary.statutory_rows_count > 0
    assert summary.rule_counts["SA6"] == 1
    assert summary.rule_counts["SA1"] > 0
    assert summary.rule_counts["SA5"] > 0
    assert summary.runtime_ms < 2000.0
