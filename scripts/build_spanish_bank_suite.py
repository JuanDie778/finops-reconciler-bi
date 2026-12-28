"""Generate deterministic Spanish SME banking & ERP suite (Norma 43, SEPA CAMT.053, CSV/Excel).

Explicitly separated from the real Chicago municipal public payments dataset:
this controlled suite exercises Spanish banking standards and 15 accounting/BI failure traps.
"""

from __future__ import annotations

import csv
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl

from finops_reconciler_bi.ingest.norma43 import format_norma43_statement

ROOT_DIR = Path(__file__).resolve().parents[1]
SUITE_DIR = ROOT_DIR / "data" / "spanish_bank_suite"
FIXTURES_DIR = ROOT_DIR / "tests" / "fixtures" / "spanish_bank_suite"


def _build_camt053_xml() -> str:
    """Build valid ISO 20022 SEPA CAMT.053 XML for CaixaBank account ES9121000418450200051332."""
    return """<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">
  <BkToCstmrStmt>
    <GrpHdr>
      <MsgId>CAMT053-CAIXABANK-202603</MsgId>
      <CreDtTm>2026-04-01T07:00:00Z</CreDtTm>
    </GrpHdr>
    <Stmt>
      <Id>STMT-CAIXA-2026-03</Id>
      <Acct>
        <Id><IBAN>ES9121000418450200051332</IBAN></Id>
        <Ccy>EUR</Ccy>
      </Acct>
      <Bal>
        <Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp>
        <Amt Ccy="EUR">20000.00</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd>
        <Dt><Dt>2026-03-01</Dt></Dt>
      </Bal>
      <Bal>
        <Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp>
        <Amt Ccy="EUR">34437.00</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd>
        <Dt><Dt>2026-04-01</Dt></Dt>
      </Bal>
      <!-- Internal transfer IN pairing with Santander -10000.00 EUR within 1 day -->
      <Ntry>
        <Amt Ccy="EUR">10000.00</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd>
        <BookgDt><Dt>2026-03-11</Dt></BookgDt>
        <ValDt><Dt>2026-03-11</Dt></ValDt>
        <AcctSvcrRef>TRF-PROPIO-01</AcctSvcrRef>
        <NtryDtls>
          <TxDtls>
            <Refs><EndToEndId>TRF-PROPIO-01</EndToEndId></Refs>
            <RltdPties><Dbtr><Nm>CUENTA PROPIA SANTANDER</Nm></Dbtr></RltdPties>
            <RmtInf><Ustrd>TRASPASO TESORERIA PROPIA</Ustrd></RmtInf>
          </TxDtls>
        </NtryDtls>
      </Ntry>
      <!-- Supplier alias: MOVISTAR EMPRESAS -> TELEFONICA DE ESPANA -->
      <Ntry>
        <Amt Ccy="EUR">363.00</Amt>
        <CdtDbtInd>DBIT</CdtDbtInd>
        <BookgDt><Dt>2026-03-14</Dt></BookgDt>
        <ValDt><Dt>2026-03-14</Dt></ValDt>
        <AcctSvcrRef>SEPA-TEL-0314</AcctSvcrRef>
        <NtryDtls>
          <TxDtls>
            <Refs><EndToEndId>FAC-TEL-2026-03</EndToEndId></Refs>
            <RltdPties><Cdtr><Nm>MOVISTAR EMPRESAS*</Nm></Cdtr></RltdPties>
            <RmtInf><Ustrd>FACTURA TELECOM MARZO</Ustrd></RmtInf>
          </TxDtls>
        </NtryDtls>
      </Ntry>
      <!-- Clean customer inflow -->
      <Ntry>
        <Amt Ccy="EUR">6000.00</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd>
        <BookgDt><Dt>2026-03-20</Dt></BookgDt>
        <ValDt><Dt>2026-03-20</Dt></ValDt>
        <AcctSvcrRef>COB-CLI-0320</AcctSvcrRef>
        <NtryDtls>
          <TxDtls>
            <Refs><EndToEndId>COB-CLI-2026-02</EndToEndId></Refs>
            <RltdPties><Dbtr><Nm>INDUSTRIAS LEVANTE S.A.</Nm></Dbtr></RltdPties>
            <RmtInf><Ustrd>COBRO FACTURA SERVICIOS BI</Ustrd></RmtInf>
          </TxDtls>
        </NtryDtls>
      </Ntry>
      <!-- UTC month-end boundary: 2026-03-31T22:30:00Z = 2026-04-01 00:30 CEST in Europe/Madrid -->
      <Ntry>
        <Amt Ccy="EUR">1200.00</Amt>
        <CdtDbtInd>DBIT</CdtDbtInd>
        <BookgDt><DtTm>2026-03-31T22:30:00Z</DtTm></BookgDt>
        <ValDt><Dt>2026-04-01</Dt></ValDt>
        <AcctSvcrRef>SEPA-CLOUD-0401</AcctSvcrRef>
        <NtryDtls>
          <TxDtls>
            <Refs><EndToEndId>FAC-GCP-2026-04</EndToEndId></Refs>
            <RltdPties><Cdtr><Nm>GOOGLE CLOUD EMEA</Nm></Cdtr></RltdPties>
            <RmtInf><Ustrd>CONSUMO CLOUD ABRIL CEST</Ustrd></RmtInf>
          </TxDtls>
        </NtryDtls>
      </Ntry>
    </Stmt>
  </BkToCstmrStmt>
</Document>
"""


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _write_xlsx(path: Path, sheet_name: str, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    ws.append(fieldnames)
    for row in rows:
        ws.append([row.get(k, "") for k in fieldnames])
    wb.save(path)


def build_suite(target_dir: Path | None = None) -> dict[str, Any]:
    out_dir = target_dir or SUITE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Valid Spanish AEB Norma 43 statement (Santander ES-N43-0049-1234-0001234567)
    n43_movements: list[dict[str, object]] = [
        {
            "booking_date": date(2026, 3, 2),
            "amount": Decimal("18500.00"),
            "bank_ref": "COB-2026-001",
            "end_to_end_id": "COB-2026-001",
            "counterparty": "DISTRIBUCIONES CENTRO S.A.",
            "concept": "COBRO FACTURA V-2026-001",
        },
        {
            "booking_date": date(2026, 3, 4),
            "amount": Decimal("-1210.00"),
            "bank_ref": "PAG-2026-001",
            "end_to_end_id": "FAC-SUM-001",
            "counterparty": "SUMINISTROS IBERICOS S.L.",
            "concept": "PAGO FAC-SUM-001",
        },
        {
            "booking_date": date(2026, 3, 5),
            "amount": Decimal("-1001.00"),
            "bank_ref": "PAG-2026-002",
            "end_to_end_id": "FAC-PO-BOUND",
            "counterparty": "COMPONENTES PRECISION S.L.",
            "concept": "PAGO FRONTERA PO 0.1%",
        },
        {
            "booking_date": date(2026, 3, 6),
            "amount": Decimal("-2420.00"),
            "bank_ref": "PAG-2026-003",
            "end_to_end_id": "FAC-END-003",
            "counterparty": "ENDESA ENERGIA S.A.U.",
            "concept": "SUMINISTRO ELECTRICO NAVE",
        },
        # SEPA Batch 1-to-3: 1000.00 + 1420.00 + 1210.00 = 3630.00
        {
            "booking_date": date(2026, 3, 9),
            "amount": Decimal("-3630.00"),
            "bank_ref": "REM-2026-0301",
            "end_to_end_id": "REM-2026-0301",
            "counterparty": "LOGISTICA NORTE S.L.",
            "concept": "REMESA SEPA 3 FACTURAS",
        },
        # Alias descriptor: AMZN MKTP ES*84K92L -> AMAZON EU
        {
            "booking_date": date(2026, 3, 10),
            "amount": Decimal("-484.00"),
            "bank_ref": "CRD-AMZ-0310",
            "end_to_end_id": "CRD-AMZ-0310",
            "counterparty": "AMZN MKTP ES*84K92L",
            "concept": "COMPRA MATERIAL OFICINA",
        },
        # Internal transfer OUT pairing with CaixaBank CAMT.053 +10000.00 EUR
        {
            "booking_date": date(2026, 3, 10),
            "amount": Decimal("-10000.00"),
            "bank_ref": "TRF-PROPIO-01",
            "end_to_end_id": "TRF-PROPIO-01",
            "counterparty": "CUENTA PROPIA CAIXABANK",
            "concept": "TRASPASO TESORERIA INTERNO",
        },
        # N-to-1 Installments: two 750.00 payments settling 1500.00 invoice
        {
            "booking_date": date(2026, 3, 12),
            "amount": Decimal("-750.00"),
            "bank_ref": "INST-2026-09",
            "end_to_end_id": "INST-2026-09",
            "counterparty": "CONSULTORIA DATOS SUR S.L.",
            "concept": "PLAZO 1 DE 2 PROYECTO BI",
        },
        {
            "booking_date": date(2026, 3, 19),
            "amount": Decimal("-750.00"),
            "bank_ref": "INST-2026-09",
            "end_to_end_id": "INST-2026-09",
            "counterparty": "CONSULTORIA DATOS SUR S.L.",
            "concept": "PLAZO 2 DE 2 PROYECTO BI",
        },
        # Partial payment (-600.00 against -1000.00 invoice)
        {
            "booking_date": date(2026, 3, 16),
            "amount": Decimal("-600.00"),
            "bank_ref": "PART-2026-11",
            "end_to_end_id": "PART-2026-11",
            "counterparty": "IMPRENTA GRAFICA MADRID S.L.",
            "concept": "ANTICIPO 60% CATALOGOS",
        },
        # Wrong payee: ref matches ERP Logistica Norte, bank paid another vendor
        {
            "booking_date": date(2026, 3, 18),
            "amount": Decimal("-890.00"),
            "bank_ref": "WP-2026-07",
            "end_to_end_id": "WP-2026-07",
            "counterparty": "PROVEEDOR ERRONEO EXTERNAL S.L.",
            "concept": "TRANSFERENCIA BENEFICIARIO ERRONEO",
        },
        # Unmatched bank fee
        {
            "booking_date": date(2026, 3, 25),
            "amount": Decimal("-45.00"),
            "bank_ref": "FEE-2026-03",
            "end_to_end_id": "FEE-2026-03",
            "counterparty": "BANCO SANTANDER S.A.",
            "concept": "COMISION MANTENIMIENTO TRIMESTRAL",
        },
    ]

    n43_valid = format_norma43_statement(
        entity="0049",
        branch="1234",
        account_number="0001234567",
        owner_name="PYME IBERICA FINOPS S.L.",
        statement_from=date(2026, 3, 1),
        statement_to=date(2026, 3, 31),
        opening_balance=Decimal("50000.00"),
        movements=n43_movements,
        currency="EUR",
    )
    (out_dir / "bank_santander_mar2026.n43").write_text(n43_valid, encoding="utf-8")

    # 2. Corrupt Norma 43 statement (Record 33 closing balance shifted by +100.00 EUR -> FOP-BANK-001)
    n43_corrupt = format_norma43_statement(
        entity="0049",
        branch="1234",
        account_number="0001234567",
        owner_name="PYME IBERICA FINOPS S.L.",
        statement_from=date(2026, 3, 1),
        statement_to=date(2026, 3, 31),
        opening_balance=Decimal("50000.00"),
        movements=n43_movements[:4],
        currency="EUR",
        corrupt_closing_cents_delta=10000,
    )
    (out_dir / "bank_santander_corrupt_r33.n43").write_text(n43_corrupt, encoding="utf-8")

    # 3. Valid SEPA CAMT.053 XML (CaixaBank)
    (out_dir / "bank_caixabank_sepa_mar2026.xml").write_text(_build_camt053_xml(), encoding="utf-8")

    # 4. BBVA CSV statements with sign convention (CARGO/ABONO), UTC->Madrid cutoff, quarantine row & 6-day overlap
    bbva_fields = [
        "account_id",
        "booking_timestamp",
        "amount",
        "direction",
        "currency",
        "counterparty",
        "bank_ref",
        "concept",
    ]
    bbva_part1 = [
        {
            "account_id": "ES-BBVA-0182-9001",
            "booking_timestamp": "2026-03-15T10:15:00Z",
            "amount": "520,00 EUR",
            "direction": "CARGO",
            "currency": "EUR",
            "counterparty": "MICROSOFT IRELAND OPERATIONS",
            "bank_ref": "BBVA-MSFT-0315",
            "concept": "LICENCIAS M365 Y POWER BI PRO",
        },
        {
            "account_id": "ES-BBVA-0182-9001",
            "booking_timestamp": "2026-03-18T14:00:00Z",
            "amount": "310,00 EUR",
            "direction": "CARGO",
            "currency": "EUR",
            "counterparty": "CORREOS EXPRESS S.A.",
            "bank_ref": "BBVA-COR-0318",
            "concept": "PAQUETERIA NACIONAL MARZO",
        },
        # Corrupted amount note -> routed to quarantine_records (never 0.0)
        {
            "account_id": "ES-BBVA-0182-9001",
            "booking_timestamp": "2026-03-19T09:00:00Z",
            "amount": "1.250,00 (pte confirmar)",
            "direction": "CARGO",
            "currency": "EUR",
            "counterparty": "PROVEEDOR NOTA RUIDOSA S.L.",
            "bank_ref": "BBVA-CORRUPT-01",
            "concept": "APUNTE CON NOTA EN COLUMNA IMPORTE",
        },
    ]
    bbva_part2_overlap = [
        # 6-day overlap repeats these two rows identically -> deduplicated idempotently!
        bbva_part1[0],
        bbva_part1[1],
        {
            "account_id": "ES-BBVA-0182-9001",
            "booking_timestamp": "2026-03-27T11:30:00Z",
            "amount": "415,00 EUR",
            "direction": "CARGO",
            "currency": "EUR",
            "counterparty": "RENFE VIAJEROS S.M.E.",
            "bank_ref": "BBVA-RENFE-0327",
            "concept": "DESPLAZAMIENTO COMERCIAL MADRID-BCN",
        },
    ]
    _write_csv(out_dir / "bank_bbva_csv_part1.csv", bbva_fields, bbva_part1)
    _write_csv(out_dir / "bank_bbva_csv_part2_overlap.csv", bbva_fields, bbva_part2_overlap)

    # 5. Header drift trap CSV (booking_timestamp silently renamed -> FOP-SCHEMA-001)
    drift_fields = ["account_id", "Value_Date", "amount", "currency", "counterparty", "bank_ref"]
    _write_csv(
        out_dir / "bank_header_drift_trap.csv",
        drift_fields,
        [
            {
                "account_id": "ES-BBVA-0182-9001",
                "Value_Date": "2026-03-20",
                "amount": "-250.00",
                "currency": "EUR",
                "counterparty": "PROVEEDOR DERIVA S.L.",
                "bank_ref": "DRIFT-01",
            }
        ],
    )

    # 6. ERP Ledger (Excel + CSV) covering all reconciliation, controls C1-C8 & anti-fan-out scenarios
    ledger_fields = [
        "entry_id",
        "doc_type",
        "account_id",
        "booking_date",
        "due_date",
        "payment_date",
        "amount",
        "currency",
        "po_number",
        "po_amount",
        "invoice_ref",
        "payment_ref",
        "vendor_name",
        "department_id",
        "department_name",
        "payment_method",
        "batch_ref",
    ]
    ledger_rows: list[dict[str, Any]] = [
        {
            "entry_id": "LED-001",
            "doc_type": "REVENUE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-02",
            "due_date": "2026-03-02",
            "payment_date": "2026-03-02",
            "amount": "18500.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "COB-2026-001",
            "payment_ref": "COB-2026-001",
            "vendor_name": "Distribuciones Centro S.A.",
            "department_id": "SALES",
            "department_name": "Comercial",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        {
            "entry_id": "LED-002",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-04",
            "due_date": "2026-03-10",
            "payment_date": "2026-03-04",
            "amount": "-1210.00",
            "currency": "EUR",
            "po_number": "PO-101",
            "po_amount": "1210.00",
            "invoice_ref": "FAC-SUM-001",
            "payment_ref": "PAG-2026-001",
            "vendor_name": "Suministros Ibericos S.L.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # Exact 0.1% PO boundary: PO 1000.00 vs Invoice 1001.00 -> MUST PASS in Decimal!
        {
            "entry_id": "LED-003",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-05",
            "due_date": "2026-03-15",
            "payment_date": "2026-03-05",
            "amount": "-1001.00",
            "currency": "EUR",
            "po_number": "PO-102",
            "po_amount": "1000.00",
            "invoice_ref": "FAC-PO-BOUND",
            "payment_ref": "PAG-2026-002",
            "vendor_name": "Componentes Precision S.L.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        {
            "entry_id": "LED-004",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-06",
            "due_date": "2026-03-20",
            "payment_date": "2026-03-06",
            "amount": "-2420.00",
            "currency": "EUR",
            "po_number": "PO-103",
            "po_amount": "2420.00",
            "invoice_ref": "FAC-END-003",
            "payment_ref": "PAG-2026-003",
            "vendor_name": "Endesa Energia S.A.U.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # 3 invoices settled by 1 SEPA batch REM-2026-0301 (-3630.00 EUR)
        {
            "entry_id": "LED-005A",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-08",
            "due_date": "2026-03-20",
            "payment_date": "2026-03-09",
            "amount": "-1000.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "FAC-LOG-101",
            "payment_ref": "",
            "vendor_name": "Logistica Norte S.L.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "SEPA_BATCH",
            "batch_ref": "REM-2026-0301",
        },
        {
            "entry_id": "LED-005B",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-08",
            "due_date": "2026-03-20",
            "payment_date": "2026-03-09",
            "amount": "-1420.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "FAC-LOG-102",
            "payment_ref": "",
            "vendor_name": "Logistica Norte S.L.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "SEPA_BATCH",
            "batch_ref": "REM-2026-0301",
        },
        {
            "entry_id": "LED-005C",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-09",
            "due_date": "2026-03-20",
            "payment_date": "2026-03-09",
            "amount": "-1210.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "FAC-LOG-103",
            "payment_ref": "",
            "vendor_name": "Logistica Norte S.L.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "SEPA_BATCH",
            "batch_ref": "REM-2026-0301",
        },
        # Alias match: ERP has Amazon EU S.a r.l., bank has AMZN MKTP ES*84K92L
        {
            "entry_id": "LED-006",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-10",
            "due_date": "2026-03-15",
            "payment_date": "2026-03-10",
            "amount": "-484.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "FAC-AMZ-006",
            "payment_ref": "",
            "vendor_name": "Amazon EU S.a r.l.",
            "department_id": "IT",
            "department_name": "Tecnologia y BI",
            "payment_method": "CARD",
            "batch_ref": "",
        },
        # N-to-1 Installments: single -1500.00 invoice paid in two -750.00 installments
        {
            "entry_id": "LED-007",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-11",
            "due_date": "2026-03-30",
            "payment_date": "2026-03-19",
            "amount": "-1500.00",
            "currency": "EUR",
            "po_number": "PO-107",
            "po_amount": "1500.00",
            "invoice_ref": "INST-2026-09",
            "payment_ref": "INST-2026-09",
            "vendor_name": "Consultoria Datos Sur S.L.",
            "department_id": "IT",
            "department_name": "Tecnologia y BI",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # Partial payment: -1000.00 invoice with only -600.00 settled
        {
            "entry_id": "LED-008",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-15",
            "due_date": "2026-03-31",
            "payment_date": "2026-03-16",
            "amount": "-1000.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "PART-2026-11",
            "payment_ref": "PART-2026-11",
            "vendor_name": "Imprenta Grafica Madrid S.L.",
            "department_id": "FIN",
            "department_name": "Finanzas y Admin",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # Wrong payee break
        {
            "entry_id": "LED-009",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-18",
            "due_date": "2026-03-25",
            "payment_date": "2026-03-18",
            "amount": "-890.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "WP-2026-07",
            "payment_ref": "WP-2026-07",
            "vendor_name": "Logistica Norte S.L.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # Alias match on CaixaBank CAMT.053: Telefonica de Espana <-> MOVISTAR EMPRESAS*
        {
            "entry_id": "LED-010",
            "doc_type": "INVOICE",
            "account_id": "ES9121000418450200051332",
            "booking_date": "2026-03-14",
            "due_date": "2026-03-20",
            "payment_date": "2026-03-14",
            "amount": "-363.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "FAC-TEL-2026-03",
            "payment_ref": "SEPA-TEL-0314",
            "vendor_name": "Telefonica de Espana S.A.U.",
            "department_id": "IT",
            "department_name": "Tecnologia y BI",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # CaixaBank clean customer revenue
        {
            "entry_id": "LED-011",
            "doc_type": "REVENUE",
            "account_id": "ES9121000418450200051332",
            "booking_date": "2026-03-20",
            "due_date": "2026-03-20",
            "payment_date": "2026-03-20",
            "amount": "6000.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "COB-CLI-2026-02",
            "payment_ref": "COB-CLI-0320",
            "vendor_name": "Industrias Levante S.A.",
            "department_id": "SALES",
            "department_name": "Comercial",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # BBVA CSV matched items
        {
            "entry_id": "LED-012",
            "doc_type": "INVOICE",
            "account_id": "ES-BBVA-0182-9001",
            "booking_date": "2026-03-15",
            "due_date": "2026-03-20",
            "payment_date": "2026-03-15",
            "amount": "-520.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "BBVA-MSFT-0315",
            "payment_ref": "BBVA-MSFT-0315",
            "vendor_name": "Microsoft Ireland Operations Ltd",
            "department_id": "IT",
            "department_name": "Tecnologia y BI",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        {
            "entry_id": "LED-013",
            "doc_type": "INVOICE",
            "account_id": "ES-BBVA-0182-9001",
            "booking_date": "2026-03-18",
            "due_date": "2026-03-25",
            "payment_date": "2026-03-18",
            "amount": "-310.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "BBVA-COR-0318",
            "payment_ref": "BBVA-COR-0318",
            "vendor_name": "Sociedad Estatal Correos S.A.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        {
            "entry_id": "LED-014",
            "doc_type": "EXPENSE",
            "account_id": "ES-BBVA-0182-9001",
            "booking_date": "2026-03-27",
            "due_date": "2026-03-20",  # Intentionally late -> C7 / LATE_PAYMENT
            "payment_date": "2026-03-27",
            "amount": "-415.00",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "BBVA-RENFE-0327",
            "payment_ref": "BBVA-RENFE-0327",
            "vendor_name": "Renfe Viajeros S.M.E.",
            "department_id": "FIN",
            "department_name": "Finanzas y Admin",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # Cash opt-out expense (D3): counts in FIN spend, zero bank break!
        {
            "entry_id": "LED-015",
            "doc_type": "EXPENSE",
            "account_id": "CAJA-CHICA-MAD",
            "booking_date": "2026-03-22",
            "due_date": "",
            "payment_date": "2026-03-22",
            "amount": "-85.50",
            "currency": "EUR",
            "po_number": "",
            "po_amount": "",
            "invoice_ref": "CAJA-0322",
            "payment_ref": "",
            "vendor_name": "Papeleria Barrio Salamanca",
            "department_id": "FIN",
            "department_name": "Finanzas y Admin",
            "payment_method": "CASH",
            "batch_ref": "",
        },
        # Missing bank txn + PO breach (C3: PO 1000.00 vs Invoice 1080.00)
        {
            "entry_id": "LED-016",
            "doc_type": "INVOICE",
            "account_id": "ES-N43-0049-1234-0001234567",
            "booking_date": "2026-03-24",
            "due_date": "2026-03-30",
            "payment_date": "",
            "amount": "-1080.00",
            "currency": "EUR",
            "po_number": "PO-116",
            "po_amount": "1000.00",
            "invoice_ref": "FAC-OVERPO-116",
            "payment_ref": "PAG-PEND-116",
            "vendor_name": "Suministros Ibericos S.L.",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "payment_method": "BANK",
            "batch_ref": "",
        },
        # April 2026 entry matching the UTC->Europe/Madrid boundary txn (2026-03-31T22:30:00Z -> 2026-04-01)
        {
            "entry_id": "LED-017",
            "doc_type": "INVOICE",
            "account_id": "ES9121000418450200051332",
            "booking_date": "2026-04-01",
            "due_date": "2026-04-15",
            "payment_date": "2026-04-01",
            "amount": "-1200.00",
            "currency": "EUR",
            "po_number": "PO-201",
            "po_amount": "1200.00",
            "invoice_ref": "FAC-GCP-2026-04",
            "payment_ref": "SEPA-CLOUD-0401",
            "vendor_name": "Google Ireland Limited",
            "department_id": "IT",
            "department_name": "Tecnologia y BI",
            "payment_method": "BANK",
            "batch_ref": "",
        },
    ]

    _write_csv(out_dir / "erp_ledger_mar2026.csv", ledger_fields, ledger_rows)
    _write_xlsx(out_dir / "erp_ledger_mar2026.xlsx", "ERP_Ledger", ledger_fields, ledger_rows)

    # 7. Monthly budget (monthly grain: OPS, IT, FIN, MKT for 2026-03 and IT for 2026-04)
    budget_fields = ["year_month", "department_id", "department_name", "budget_amount", "currency"]
    budget_rows = [
        {
            "year_month": "2026-03",
            "department_id": "OPS",
            "department_name": "Operaciones",
            "budget_amount": "12000.00",
            "currency": "EUR",
        },
        {
            "year_month": "2026-03",
            "department_id": "IT",
            "department_name": "Tecnologia y BI",
            "budget_amount": "3500.00",
            "currency": "EUR",
        },
        {
            "year_month": "2026-03",
            "department_id": "FIN",
            "department_name": "Finanzas y Admin",
            "budget_amount": "2000.00",
            "currency": "EUR",
        },
        {
            "year_month": "2026-03",
            "department_id": "MKT",
            "department_name": "Marketing",
            "budget_amount": "4000.00",
            "currency": "EUR",
        },
        {
            "year_month": "2026-04",
            "department_id": "IT",
            "department_name": "Tecnologia y BI",
            "budget_amount": "3500.00",
            "currency": "EUR",
        },
    ]
    _write_csv(out_dir / "budget_monthly_2026.csv", budget_fields, budget_rows)

    summary = {
        "output_dir": str(out_dir),
        "files_generated": sorted(p.name for p in out_dir.iterdir() if p.is_file()),
        "ledger_rows": len(ledger_rows),
        "budget_rows": len(budget_rows),
        "bbva_csv_balances": {
            "account_id": "ES-BBVA-0182-9001",
            "iban": "ES1201820001000000009001",
            "currency": "EUR",
            "opening_balance": "10000.00",
            "closing_balance": "8755.00",
        },
    }
    (out_dir / "suite_manifest.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return summary


def main() -> None:
    res_data = build_suite(SUITE_DIR)
    res_fx = build_suite(FIXTURES_DIR)
    print(f"Suite bancaria ES generada en {res_data['output_dir']} ({len(res_data['files_generated'])} archivos).")
    print(f"Fixtures offline sincronizados en {res_fx['output_dir']}.")


if __name__ == "__main__":
    main()
