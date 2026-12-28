"""Tests for 3-way reconciliation engine: 1:1, 1:N SEPA batches, N:1 installments, aliases, transfers, cash, breaks."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from finops_reconciler_bi.domain.models import CanonicalBankTxn, LedgerEntry
from finops_reconciler_bi.domain.money import decimal_to_cents, quantize_cents
from finops_reconciler_bi.domain.vendor_norm import resolve_vendor_group
from finops_reconciler_bi.ingest.camt053 import parse_camt053_xml
from finops_reconciler_bi.reconcile.classifications import detect_internal_transfers
from finops_reconciler_bi.reconcile.matcher import reconcile_ledger_and_bank


def _led(
    eid: str,
    bdate: date,
    amt: str,
    vendor: str,
    *,
    ccy: str = "EUR",
    due: date | None = None,
    pref: str = "",
    iref: str = "",
    batch: str = "",
    method: str = "BANK",
) -> LedgerEntry:
    d = quantize_cents(amt)
    vk, vg, _ = resolve_vendor_group(vendor)
    return LedgerEntry(
        entry_id=eid,
        doc_type="INVOICE",
        account_id="ES-A",
        booking_date=bdate,
        due_date=due,
        amount=d,
        amount_cents=decimal_to_cents(d),
        currency=ccy,
        invoice_ref=iref,
        payment_ref=pref,
        vendor_raw=vendor,
        vendor_key=vk,
        vendor_group=vg,
        payment_method=method,  # type: ignore[arg-type]
        batch_ref=batch,
    )


def _bnk(
    tid: str,
    acct: str,
    bdate: date,
    amt: str,
    cp: str,
    *,
    ccy: str = "EUR",
    ref: str = "",
) -> CanonicalBankTxn:
    d = quantize_cents(amt)
    vk, vg, _ = resolve_vendor_group(cp)
    return CanonicalBankTxn(
        txn_id=tid,
        dedup_key=f"dk-{tid}",
        account_id=acct,
        booking_date=bdate,
        value_date=bdate,
        amount=d,
        amount_cents=decimal_to_cents(d),
        currency=ccy,
        direction="CREDIT" if d >= 0 else "DEBIT",
        bank_ref=ref,
        end_to_end_id=ref,
        counterparty_raw=cp,
        vendor_key=vk,
        vendor_group=vg,
        concept=cp,
        source_format="csv",
    )


def test_empty_inputs_and_cash_opt_out() -> None:
    e0, b0, br0 = reconcile_ledger_and_bank([], [])
    assert e0 == [] and b0 == [] and br0 == []

    e_cash = [_led("C1", date(2026, 3, 15), "-42.50", "Cafeteria", method="CASH")]
    ce, _, bridges = reconcile_ledger_and_bank(e_cash, [])
    assert ce[0].classification == "RECON_OPT_OUT_CASH"
    assert len(bridges) == 1
    assert bridges[0].status == "RECON_OPT_OUT_CASH"


def test_internal_transfer_pairing_rules() -> None:
    # Different accounts within +-2 days -> paired
    t_out = _bnk("T1", "ES-SANT", date(2026, 3, 10), "-5000.00", "CUENTA PROPIA", ref="TRF1")
    t_in = _bnk("T2", "ES-CAIXA", date(2026, 3, 12), "5000.00", "CUENTA PROPIA", ref="TRF1")
    # Same account -> MUST NOT be paired as inter-account transfer
    t_same1 = _bnk("T3", "ES-SANT", date(2026, 3, 15), "-200.00", "REFUND", ref="R1")
    t_same2 = _bnk("T4", "ES-SANT", date(2026, 3, 15), "200.00", "REFUND", ref="R2")
    # >2 days apart -> MUST NOT be paired
    t_far1 = _bnk("T5", "ES-SANT", date(2026, 3, 1), "-1000.00", "X", ref="F1")
    t_far2 = _bnk("T6", "ES-CAIXA", date(2026, 3, 6), "1000.00", "X", ref="F2")

    out_txns, pairs = detect_internal_transfers([t_out, t_in, t_same1, t_same2, t_far1, t_far2], window_days=2)
    assert len(pairs) == 1
    assert pairs[0][1:] == ("T1", "T2")
    trf_ids = {t.txn_id for t in out_txns if t.classification == "INTERNAL_TRANSFER"}
    assert trf_ids == {"T1", "T2"}


def test_sepa_batch_1_to_n_installments_n_to_1_and_partial_payment() -> None:
    ledgers = [
        # 1-to-N batch
        _led("B1", date(2026, 3, 8), "-100.00", "Logistica Norte S.L.", batch="REM-1"),
        _led("B2", date(2026, 3, 8), "-250.00", "Logistica Norte S.L.", batch="REM-1"),
        _led("B3", date(2026, 3, 9), "-150.00", "Logistica Norte S.L.", batch="REM-1"),
        # N-to-1 installments (2 x -300 = -600)
        _led("I1", date(2026, 3, 10), "-600.00", "Consultoria Sur S.L.", pref="INST-1"),
        # Partial payment (-400 paid of -1000)
        _led("P1", date(2026, 3, 12), "-1000.00", "Imprenta Madrid S.L.", pref="PART-1"),
    ]
    banks = [
        _bnk("BK-REM", "ES-A", date(2026, 3, 9), "-500.00", "LOGISTICA NORTE S.L.", ref="REM-1"),
        _bnk("BK-I1", "ES-A", date(2026, 3, 11), "-300.00", "CONSULTORIA SUR S.L.", ref="INST-1"),
        _bnk("BK-I2", "ES-A", date(2026, 3, 18), "-300.00", "CONSULTORIA SUR S.L.", ref="INST-1"),
        _bnk("BK-P1", "ES-A", date(2026, 3, 14), "-400.00", "IMPRENTA MADRID S.L.", ref="PART-1"),
    ]
    _, _, bridges = reconcile_ledger_and_bank(ledgers, banks)
    by_status = {b.status: b for b in bridges}
    assert "MATCHED_BATCH_1_TO_N" in by_status
    assert set(by_status["MATCHED_BATCH_1_TO_N"].ledger_entry_ids) == {"B1", "B2", "B3"}
    assert "MATCHED_INSTALLMENTS_N_TO_1" in by_status
    assert set(by_status["MATCHED_INSTALLMENTS_N_TO_1"].bank_txn_ids) == {"BK-I1", "BK-I2"}
    assert "PARTIAL_PAYMENT" in by_status
    assert by_status["PARTIAL_PAYMENT"].delta_amount == Decimal("-600.00")


def test_exception_priority_statuses_duplicate_currency_sign_wrong_payee_late_missing() -> None:
    ledgers = [
        # Duplicate ledger entry (only 1 bank txn exists)
        _led("D1", date(2026, 3, 5), "-200.00", "Proveedor Dup S.L.", iref="INV-D1", pref="REF-D1"),
        _led("D2", date(2026, 3, 5), "-200.00", "Proveedor Dup S.L.", iref="INV-D1", pref="REF-D1"),
        # Currency mismatch
        _led("CCY1", date(2026, 3, 6), "-300.00", "Cloud US Inc", ccy="EUR", pref="REF-CCY"),
        # Sign mismatch
        _led("SGN1", date(2026, 3, 7), "-400.00", "Proveedor Signo", pref="REF-SGN"),
        # Wrong payee
        _led("WP1", date(2026, 3, 8), "-500.00", "Proveedor Esperado S.L.", pref="REF-WP"),
        # Late payment
        _led("LATE1", date(2026, 3, 1), "-150.00", "Proveedor Tarde S.L.", due=date(2026, 3, 10), pref="REF-LATE"),
        # Missing bank txn
        _led("MISS1", date(2026, 3, 15), "-777.00", "Proveedor Sin Banco"),
    ]
    banks = [
        _bnk("BD1", "ES-A", date(2026, 3, 5), "-200.00", "PROVEEDOR DUP S.L.", ref="REF-D1"),
        _bnk("BCCY", "ES-A", date(2026, 3, 6), "-300.00", "CLOUD US INC", ccy="USD", ref="REF-CCY"),
        _bnk("BSGN", "ES-A", date(2026, 3, 7), "400.00", "PROVEEDOR SIGNO", ref="REF-SGN"),
        _bnk("BWP", "ES-A", date(2026, 3, 8), "-500.00", "OTRO BENEFICIARIO S.L.", ref="REF-WP"),
        _bnk("BLATE", "ES-A", date(2026, 3, 15), "-150.00", "PROVEEDOR TARDE S.L.", ref="REF-LATE"),
        _bnk("BUNM", "ES-A", date(2026, 3, 20), "-35.00", "BANCO COMISION", ref="REF-FEE"),
    ]
    _, _, bridges = reconcile_ledger_and_bank(ledgers, banks, sign_aware=True)
    statuses = {b.status for b in bridges}
    assert {
        "MATCHED",
        "DUPLICATE",
        "CURRENCY_MISMATCH",
        "AMOUNT_MISMATCH",
        "WRONG_PAYEE",
        "LATE_PAYMENT",
        "MISSING_BANK_TXN",
        "UNMATCHED_BANK_TXN",
    }.issubset(statuses)


def test_camt053_multi_vendor_sepa_batch_reconciles_by_btch_id_and_by_individual_e2e_refs() -> None:
    xml_batch = """<?xml version="1.0" encoding="UTF-8"?>
    <Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08">
      <BkToCstmrStmt>
        <Stmt>
          <Acct><Id><IBAN>ES9121000418450200051332</IBAN></Id><Ccy>EUR</Ccy></Acct>
          <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">1000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-01</Dt></Dt></Bal>
          <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">700.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-31</Dt></Dt></Bal>
          <Ntry>
            <Amt Ccy="EUR">300.00</Amt>
            <CdtDbtInd>DBIT</CdtDbtInd>
            <BookgDt><Dt>2026-03-15</Dt></BookgDt>
            <NtryDtls>
              <Btch><PmtInfId>REM-SEPA-0315</PmtInfId></Btch>
              <TxDtls>
                <Refs><EndToEndId>E2E-MV-1</EndToEndId></Refs>
                <RltdPties><Cdtr><Nm>PROVEEDOR UNO S.L.</Nm></Cdtr></RltdPties>
                <RmtInf><Ustrd>PAGO 1</Ustrd></RmtInf>
              </TxDtls>
              <TxDtls>
                <Refs><EndToEndId>NOTPROVIDED</EndToEndId><TxId>TX-MV-2</TxId></Refs>
                <RltdPties><Cdtr><Nm>PROVEEDOR DOS S.A.</Nm></Cdtr></RltdPties>
                <RmtInf><Ustrd>PAGO 2</Ustrd></RmtInf>
              </TxDtls>
            </NtryDtls>
          </Ntry>
        </Stmt>
      </BkToCstmrStmt>
    </Document>"""
    _, bank_txns = parse_camt053_xml(xml_batch, source_file="mv_batch.xml")

    # 1. Reconciles via <Btch><PmtInfId> matched to ERP batch_ref
    ledgers_with_batch = [
        _led("MV-1", date(2026, 3, 15), "-100.00", "Proveedor Uno S.L.", batch="REM-SEPA-0315"),
        _led("MV-2", date(2026, 3, 15), "-200.00", "Proveedor Dos S.A.", batch="REM-SEPA-0315"),
    ]
    _, _, br1 = reconcile_ledger_and_bank(ledgers_with_batch, bank_txns)
    assert len(br1) == 1
    assert br1[0].status == "MATCHED_BATCH_1_TO_N"
    assert set(br1[0].ledger_entry_ids) == {"MV-1", "MV-2"}

    # 2. Also reconciles without batch_ref when ERP entries carry individual E2E/TxId payment_refs
    ledgers_with_refs = [
        _led("MV-1", date(2026, 3, 15), "-100.00", "Proveedor Uno S.L.", pref="E2E-MV-1"),
        _led("MV-2", date(2026, 3, 15), "-200.00", "Proveedor Dos S.A.", pref="TX-MV-2"),
    ]
    _, _, br2 = reconcile_ledger_and_bank(ledgers_with_refs, bank_txns)
    assert len(br2) == 1
    assert br2[0].status == "MATCHED_BATCH_1_TO_N"
    assert set(br2[0].ledger_entry_ids) == {"MV-1", "MV-2"}
