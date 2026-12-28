"""Tests for strict Decimal money primitives, vendor normalization, Norma 43 AEB, and SEPA CAMT.053."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from finops_reconciler_bi.domain.money import (
    cents_to_decimal,
    decimal_to_cents,
    parse_money_str,
    quantize_cents,
    to_decimal,
    within_tolerance,
)
from finops_reconciler_bi.domain.vendor_norm import (
    normalize_vendor_key,
    resolve_vendor_group,
    vendor_similarity_match,
)
from finops_reconciler_bi.errors import FinOpsError
from finops_reconciler_bi.ingest.camt053 import parse_camt053_file, parse_camt053_xml
from finops_reconciler_bi.ingest.norma43 import (
    format_norma43_statement,
    parse_norma43_file,
    parse_norma43_text,
)

FIXTURES_SUITE = Path(__file__).resolve().parent / "fixtures" / "spanish_bank_suite"


def test_strict_money_rejects_floats_bools_and_embedded_notes() -> None:
    with pytest.raises(TypeError):
        to_decimal(1000.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        to_decimal(True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        to_decimal(Decimal("NaN"))
    with pytest.raises(ValueError):
        to_decimal(Decimal("Infinity"))
    with pytest.raises(ValueError):
        parse_money_str("")
    with pytest.raises(ValueError):
        parse_money_str("1.250,00 (pte confirmar)")
    with pytest.raises(ValueError):
        parse_money_str("PENDING")
    # Dates, malformed thousands grouping, consecutive separators & double signs MUST fail -> quarantine
    for bad in ("31.03.2026", "12,34,56", "1,00000", "1.23.45,67", "1..2", "(-100)", "1,234,56"):
        with pytest.raises(ValueError):
            parse_money_str(bad)

    assert parse_money_str("1.250,50 EUR") == Decimal("1250.50")
    assert parse_money_str("1.000.000") == Decimal("1000000")
    assert parse_money_str("1,000,000") == Decimal("1000000")
    assert parse_money_str("(450,25)") == Decimal("-450.25")
    assert parse_money_str("$1,234.56") == Decimal("1234.56")
    assert quantize_cents("10.005") == Decimal("10.01")
    assert cents_to_decimal(-125099) == Decimal("-1250.99")
    assert decimal_to_cents("-1250.99") == -125099
    assert within_tolerance("1001.00", "1000.00", "1.00") is True
    assert within_tolerance("1001.01", "1000.00", "1.00") is False


def test_vendor_normalization_and_parent_aliases() -> None:
    assert normalize_vendor_key("Telefónica de España, S.A.U.") == "TELEFONICA DE ESPANA"
    assert normalize_vendor_key("Suministros Ibéricos S.L.U.") == "SUMINISTROS IBERICOS"
    assert normalize_vendor_key("Acme Services, LLC.") == "ACME SERVICES"
    assert normalize_vendor_key("") == "UNKNOWN"

    vk, grp, matched = resolve_vendor_group("AMZN MKTP ES*84K92L")
    assert vk == "AMZN MKTP ES 84K92L"
    assert grp == "AMAZON EU"
    assert matched is True

    ok_alias, via_alias = vendor_similarity_match("Amazon EU S.a r.l.", "AMZN MKTP ES*84K92L")
    assert ok_alias is True and via_alias is True

    ok_tel, via_tel = vendor_similarity_match("Telefonica de Espana S.A.U.", "MOVISTAR EMPRESAS*")
    assert ok_tel is True and via_tel is True

    ok_diff, _ = vendor_similarity_match("Logistica Norte S.L.", "Proveedor Externo S.L.")
    assert ok_diff is False


def test_norma43_valid_and_corrupt_checksums() -> None:
    headers, txns = parse_norma43_file(FIXTURES_SUITE / "bank_santander_mar2026.n43")
    assert len(headers) == 1
    assert headers[0].checksum_verified is True
    assert headers[0].opening_balance == Decimal("50000.00")
    assert headers[0].opening_balance + headers[0].total_credits - headers[0].total_debits == headers[0].closing_balance
    assert len(txns) == 12
    assert all(len(t.dedup_key) == 24 for t in txns)

    # Corrupt Record 33 closing balance must fail loudly with FOP-BANK-001
    with pytest.raises(FinOpsError) as exc_info:
        parse_norma43_file(FIXTURES_SUITE / "bank_santander_corrupt_r33.n43", verify_checksum=True)
    assert exc_info.value.detail.code == "FOP-BANK-001"

    # Missing Record 88 or truncated file without Record 33 fails with FOP-BANK-001
    valid_text = (FIXTURES_SUITE / "bank_santander_mar2026.n43").read_text(encoding="utf-8")
    without_88 = "\n".join(ln for ln in valid_text.splitlines() if not ln.startswith("88"))
    with pytest.raises(FinOpsError) as exc88:
        parse_norma43_text(without_88, source_file="no88.n43")
    assert exc88.value.detail.code == "FOP-BANK-001"

    truncated = "\n".join(valid_text.splitlines()[:4])
    with pytest.raises(FinOpsError) as exc_trunc:
        parse_norma43_text(truncated, source_file="trunc.n43")
    assert exc_trunc.value.detail.code == "FOP-BANK-001"

    # Format round-trip with negative opening balance
    custom = format_norma43_statement(
        entity="0182",
        branch="0001",
        account_number="0000009999",
        owner_name="CUENTA POLIZA CREDITO",
        statement_from=date(2026, 3, 1),
        statement_to=date(2026, 3, 31),
        opening_balance=Decimal("-1500.00"),
        movements=[
            {
                "booking_date": date(2026, 3, 10),
                "amount": Decimal("2000.00"),
                "bank_ref": "ABONO-1",
                "counterparty": "CLIENTE UNO S.A.",
                "concept": "COBRO",
            }
        ],
    )
    h2, t2 = parse_norma43_text(custom, source_file="roundtrip.n43")
    assert h2[0].opening_balance == Decimal("-1500.00")
    assert h2[0].closing_balance == Decimal("500.00")
    assert t2[0].amount == Decimal("2000.00")

    # Multi-account Norma 43 + ORD: counterparty in record 2302 + trailing-after-88 rejection
    n_a = format_norma43_statement(
        entity="0049",
        branch="0001",
        account_number="0000000001",
        owner_name="CUENTA A",
        statement_from=date(2026, 3, 1),
        statement_to=date(2026, 3, 31),
        opening_balance=Decimal("100.00"),
        movements=[
            {
                "booking_date": date(2026, 3, 5),
                "amount": Decimal("-10.00"),
                "bank_ref": "R1",
                "counterparty": "CONCEPTO GENERAL",
                "concept": "DOC 1",
            }
        ],
    )
    n_b = format_norma43_statement(
        entity="0049",
        branch="0001",
        account_number="0000000002",
        owner_name="CUENTA B",
        statement_from=date(2026, 3, 1),
        statement_to=date(2026, 3, 31),
        opening_balance=Decimal("200.00"),
        movements=[
            {
                "booking_date": date(2026, 3, 6),
                "amount": Decimal("50.00"),
                "bank_ref": "R2",
                "counterparty": "CLIENTE B",
                "concept": "DOC 2",
            }
        ],
    )
    multi_lines = [ln for ln in n_a.splitlines() if not ln.startswith("88")] + [
        ln for ln in n_b.splitlines() if not ln.startswith("88")
    ]
    multi_lines.insert(3, f"2302{'ORD: PROVEEDOR REAL S.L.'.ljust(38)}{'DETALLE EXTRA'.ljust(38)}")
    multi_lines.append(f"88{'9' * 18}{len(multi_lines):06d}{' ' * 54}")
    hm, tm = parse_norma43_text("\n".join(multi_lines), source_file="multi.n43")
    assert len(hm) == 2 and len(tm) == 2
    assert tm[0].counterparty_raw == "PROVEEDOR REAL S.L."

    # Trailing record after 88 fails loudly with FOP-BANK-001
    with pytest.raises(FinOpsError) as exc_after88:
        parse_norma43_text(n_a + n_b, source_file="after88.n43")
    assert exc_after88.value.detail.code == "FOP-BANK-001"

    # Currency mismatch in record 33 fails loudly with FOP-BANK-001
    bad_ccy_33 = n_a.replace("978    \n88", "840    \n88")
    with pytest.raises(FinOpsError) as exc_ccy33:
        parse_norma43_text(bad_ccy_33, source_file="ccy33.n43")
    assert exc_ccy33.value.detail.code == "FOP-BANK-001"


def test_camt053_valid_xxe_block_and_balance_mismatch() -> None:
    headers, txns = parse_camt053_file(FIXTURES_SUITE / "bank_caixabank_sepa_mar2026.xml")
    assert len(headers) == 1
    assert headers[0].opening_balance == Decimal("20000.00")
    assert headers[0].closing_balance == Decimal("34437.00")
    assert len(txns) == 4
    # UTC timestamp 2026-03-31T22:30:00Z must convert to Europe/Madrid 2026-04-01!
    utc_txn = next(t for t in txns if t.bank_ref == "SEPA-CLOUD-0401")
    assert utc_txn.booking_date == date(2026, 4, 1)
    assert utc_txn.period_ym == "2026-04"

    # Anti-XXE rejects DOCTYPE/ENTITY immediately with FOP-BANK-002
    xxe_xml = """<?xml version="1.0"?>
    <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
    <Document><BkToCstmrStmt><Stmt></Stmt></BkToCstmrStmt></Document>"""
    with pytest.raises(FinOpsError) as exc_xxe:
        parse_camt053_xml(xxe_xml, source_file="attack.xml")
    assert exc_xxe.value.detail.code == "FOP-BANK-002"

    # Tampered CLBD closing balance raises FOP-BANK-001
    good_xml = (FIXTURES_SUITE / "bank_caixabank_sepa_mar2026.xml").read_text(encoding="utf-8")
    bad_xml = good_xml.replace("34437.00", "34999.00")
    with pytest.raises(FinOpsError) as exc_bal:
        parse_camt053_xml(bad_xml, source_file="bad_bal.xml")
    assert exc_bal.value.detail.code == "FOP-BANK-001"

    # Real-world SEPA CAMT.053 with BOTH CLBD (booked) and CLAV (available != booked) must prefer CLBD!
    camt_clav = """<?xml version="1.0" encoding="UTF-8"?>
    <Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">
      <BkToCstmrStmt>
        <Stmt>
          <Acct><Id><IBAN>ES9121000418450200051332</IBAN></Id><Ccy>EUR</Ccy></Acct>
          <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">1000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-01</Dt></Dt></Bal>
          <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">900.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-31</Dt></Dt></Bal>
          <Bal><Tp><CdOrPrtry><Cd>CLAV</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">850.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-31</Dt></Dt></Bal>
          <Ntry><Amt Ccy="EUR">100.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><BookgDt><Dt>2026-03-10</Dt></BookgDt></Ntry>
        </Stmt>
        <Stmt>
          <Acct><Id><IBAN>ES1201820001000000009001</IBAN></Id><Ccy>EUR</Ccy></Acct>
          <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">500.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-01</Dt></Dt></Bal>
          <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">700.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-31</Dt></Dt></Bal>
          <Ntry><Amt Ccy="EUR">200.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><BookgDt><Dt>2026-03-12</Dt></BookgDt></Ntry>
        </Stmt>
      </BkToCstmrStmt>
    </Document>"""
    h_cl, t_cl = parse_camt053_xml(camt_clav, source_file="multi_clav.xml")
    assert len(h_cl) == 2 and len(t_cl) == 2
    assert h_cl[0].closing_balance == Decimal("900.00")
    assert h_cl[1].closing_balance == Decimal("700.00")

    # Malformed <Amt>, bad <BookgDt>, and mixed-currency <Ntry> all raise stable FOP-BANK-001
    for mutated in (
        camt_clav.replace(">100.00<", ">CORRUPT<"),
        camt_clav.replace(">2026-03-10<", ">2026-99-99<"),
        camt_clav.replace('<Amt Ccy="EUR">100.00</Amt>', '<Amt Ccy="USD">100.00</Amt>'),
    ):
        with pytest.raises(FinOpsError) as exc_mut:
            parse_camt053_xml(mutated, source_file="bad_ntry.xml")
        assert exc_mut.value.detail.code == "FOP-BANK-001"


def test_camt053_multi_txdtls_aggregates_details_and_preserves_ntry_balance() -> None:
    multi_tx_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">
      <BkToCstmrStmt>
        <Stmt>
          <Acct><Id><IBAN>ES9121000418450200051332</IBAN></Id><Ccy>EUR</Ccy></Acct>
          <Bal>
            <Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp>
            <Amt Ccy="EUR">10000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-01</Dt></Dt>
          </Bal>
          <Bal>
            <Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp>
            <Amt Ccy="EUR">7870.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-31</Dt></Dt>
          </Bal>
          <Ntry>
            <Amt Ccy="EUR">3630.00</Amt>
            <CdtDbtInd>DBIT</CdtDbtInd>
            <BookgDt><Dt>2026-03-15</Dt></BookgDt>
            <ValDt><Dt>2026-03-15</Dt></ValDt>
            <AcctSvcrRef>REM-2026-0301</AcctSvcrRef>
            <NtryDtls>
              <TxDtls>
                <Refs><EndToEndId>E2E-101</EndToEndId></Refs>
                <RltdPties><Cdtr><Nm>PROVEEDOR ALFA S.L.</Nm></Cdtr></RltdPties>
                <RmtInf>
                  <Ustrd>FACTURA 101</Ustrd>
                  <Ustrd>LOTE MARZO</Ustrd>
                </RmtInf>
              </TxDtls>
              <TxDtls>
                <Refs><EndToEndId>E2E-102</EndToEndId></Refs>
                <RltdPties><Cdtr><Nm>PROVEEDOR BETA S.A.</Nm></Cdtr></RltdPties>
                <RmtInf><Ustrd>FACTURA 102</Ustrd></RmtInf>
              </TxDtls>
            </NtryDtls>
            <NtryDtls>
              <TxDtls>
                <Refs><EndToEndId>NOTPROVIDED</EndToEndId><TxId>TX-103</TxId></Refs>
                <RltdPties><Cdtr><Pty><Nm>PROVEEDOR ALFA S.L.</Nm></Pty></Cdtr></RltdPties>
                <RmtInf><Ustrd>FACTURA 103</Ustrd></RmtInf>
              </TxDtls>
            </NtryDtls>
          </Ntry>
          <Ntry>
            <Amt Ccy="EUR">1500.00</Amt>
            <CdtDbtInd>CRDT</CdtDbtInd>
            <BookgDt><Dt>2026-03-20</Dt></BookgDt>
            <NtryDtls>
              <TxDtls>
                <Refs><EndToEndId>E2E-C1</EndToEndId><TxId>TX-C1</TxId></Refs>
                <RltdPties><Dbtr><Nm>CLIENTE UNO S.A.</Nm></Dbtr></RltdPties>
                <RmtInf><Ustrd>COBRO A</Ustrd></RmtInf>
              </TxDtls>
              <TxDtls>
                <Refs><EndToEndId>E2E-C2</EndToEndId><TxId>TX-C2</TxId></Refs>
                <RltdPties><Dbtr><Nm>CLIENTE DOS S.L.</Nm></Dbtr></RltdPties>
                <RmtInf><Ustrd>COBRO B</Ustrd></RmtInf>
              </TxDtls>
            </NtryDtls>
          </Ntry>
        </Stmt>
      </BkToCstmrStmt>
    </Document>"""

    headers, txns = parse_camt053_xml(multi_tx_xml, source_file="multi_txdtls.xml")
    assert len(headers) == 1
    assert headers[0].checksum_verified is True
    assert headers[0].opening_balance + headers[0].total_credits - headers[0].total_debits == Decimal("7870.00")
    assert len(txns) == 2

    debit_batch, credit_batch = txns
    assert debit_batch.amount == Decimal("-3630.00")
    assert debit_batch.bank_ref == "REM-2026-0301"
    assert debit_batch.end_to_end_id == "E2E-101 | E2E-102 | TX-103"
    assert debit_batch.counterparty_raw == "PROVEEDOR ALFA S.L. | PROVEEDOR BETA S.A."
    assert debit_batch.vendor_key == "PROVEEDOR ALFA | PROVEEDOR BETA"
    assert debit_batch.vendor_group == "PROVEEDOR ALFA | PROVEEDOR BETA"
    assert debit_batch.concept == "FACTURA 101 | LOTE MARZO | FACTURA 102 | FACTURA 103"

    assert credit_batch.amount == Decimal("1500.00")
    assert credit_batch.bank_ref == "TX-C1 | TX-C2"
    assert credit_batch.end_to_end_id == "E2E-C1 | E2E-C2"
    assert credit_batch.counterparty_raw == "CLIENTE UNO S.A. | CLIENTE DOS S.L."
    assert credit_batch.vendor_key == "CLIENTE UNO | CLIENTE DOS"
    assert credit_batch.concept == "COBRO A | COBRO B"

    # Batch with <Btch><PmtInfId> (no <AcctSvcrRef>), <RmtInf><Strd>, <AddtlTxInf>, <UltmtCdtr>,
    # <InstrId>, canonical same-vendor dedup, and multi-vendor alias non-hijacking
    sepa_v08_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08">
      <BkToCstmrStmt>
        <Stmt>
          <Acct><Id><IBAN>ES9121000418450200051332</IBAN></Id><Ccy>EUR</Ccy></Acct>
          <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">5000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-01</Dt></Dt></Bal>
          <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">4000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-03-31</Dt></Dt></Bal>
          <Ntry>
            <Amt Ccy="EUR">600.00</Amt>
            <CdtDbtInd>DBIT</CdtDbtInd>
            <BookgDt><Dt>2026-03-15</Dt></BookgDt>
            <NtryDtls>
              <Btch><PmtInfId>REM-BTCH-0315</PmtInfId></Btch>
              <TxDtls>
                <Refs><EndToEndId>E2E-STRD-1</EndToEndId></Refs>
                <RltdPties><Cdtr><Pty><Nm>LOGISTICA NORTE S.L.</Nm></Pty></Cdtr></RltdPties>
                <RmtInf><Strd><CdtrRefInf><Ref>RF18-FAC-101</Ref></CdtrRefInf></Strd></RmtInf>
              </TxDtls>
              <TxDtls>
                <Refs><InstrId>INSTR-2</InstrId></Refs>
                <RltdPties><UltmtCdtr><Nm>Logistica Norte, SL</Nm></UltmtCdtr></RltdPties>
                <AddtlTxInf>INFO EXTRA 102</AddtlTxInf>
              </TxDtls>
            </NtryDtls>
          </Ntry>
          <Ntry>
            <Amt Ccy="EUR">400.00</Amt>
            <CdtDbtInd>DBIT</CdtDbtInd>
            <BookgDt><Dt>2026-03-16</Dt></BookgDt>
            <NtryDtls>
              <TxDtls>
                <Refs><EndToEndId>E2E-AMZ</EndToEndId></Refs>
                <RltdPties><Cdtr><Nm>AMZN MKTP ES*84K92L</Nm></Cdtr></RltdPties>
                <RmtInf><Ustrd>COMPRA 1</Ustrd></RmtInf>
              </TxDtls>
              <TxDtls>
                <Refs><EndToEndId>E2E-BETA</EndToEndId></Refs>
                <RltdPties><Cdtr><Nm>PROVEEDOR BETA S.A.</Nm></Cdtr></RltdPties>
                <RmtInf><Ustrd>COMPRA 2</Ustrd></RmtInf>
              </TxDtls>
            </NtryDtls>
          </Ntry>
        </Stmt>
      </BkToCstmrStmt>
    </Document>"""
    h_v08, t_v08 = parse_camt053_xml(sepa_v08_xml, source_file="sepa_v08.xml")
    assert len(h_v08) == 1 and len(t_v08) == 2
    same_v_batch, mixed_v_batch = t_v08
    assert same_v_batch.bank_ref == "REM-BTCH-0315"
    assert same_v_batch.end_to_end_id == "E2E-STRD-1 | INSTR-2"
    assert same_v_batch.counterparty_raw == "LOGISTICA NORTE S.L."
    assert same_v_batch.vendor_key == "LOGISTICA NORTE"
    assert same_v_batch.vendor_group == "LOGISTICA NORTE"
    assert same_v_batch.concept == "RF18-FAC-101 | INFO EXTRA 102"

    # Multi-vendor batch must NOT let the first vendor's alias prefix hijack vendor_group
    assert mixed_v_batch.counterparty_raw == "AMZN MKTP ES*84K92L | PROVEEDOR BETA S.A."
    assert mixed_v_batch.vendor_group == "AMAZON EU | PROVEEDOR BETA"

    # Balance tampering still fails loudly with FOP-BANK-001
    with pytest.raises(FinOpsError) as exc_bad:
        parse_camt053_xml(multi_tx_xml.replace("7870.00", "7871.00"), source_file="bad_multi.xml")
    assert exc_bad.value.detail.code == "FOP-BANK-001"
