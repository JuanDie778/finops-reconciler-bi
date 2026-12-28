"""Pydantic v2 domain contracts with strict Decimal enforcement (zero floats allowed)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from finops_reconciler_bi.domain.money import quantize_cents, to_decimal


def _strict_decimal(value: Any) -> Decimal:
    return quantize_cents(to_decimal(value))


def _strict_decimal_optional(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return quantize_cents(to_decimal(value))


StrictMoney = Annotated[Decimal, BeforeValidator(_strict_decimal)]
OptionalStrictMoney = Annotated[Decimal | None, BeforeValidator(_strict_decimal_optional)]


class BankStatementHeader(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str
    iban: str = ""
    currency: str = "EUR"
    opening_balance: StrictMoney
    closing_balance: StrictMoney
    total_debits: StrictMoney = Decimal("0.00")
    total_credits: StrictMoney = Decimal("0.00")
    debit_count: int = 0
    credit_count: int = 0
    statement_from: date | None = None
    statement_to: date | None = None
    source_format: Literal["norma43", "camt053", "csv", "excel"]
    source_file: str
    checksum_verified: bool = True


class CanonicalBankTxn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    txn_id: str
    dedup_key: str
    account_id: str
    booking_date: date
    value_date: date | None = None
    amount: StrictMoney  # Signed: >0 credit/inflow, <0 debit/outflow
    amount_cents: int
    currency: str = "EUR"
    direction: Literal["CREDIT", "DEBIT"]
    bank_ref: str = ""
    end_to_end_id: str = ""
    counterparty_raw: str = ""
    vendor_key: str = "UNKNOWN"
    vendor_group: str = "UNKNOWN"
    concept: str = ""
    source_format: Literal["norma43", "camt053", "csv", "excel"]
    source_file: str = ""
    raw_timestamp_utc: str | None = None
    classification: Literal["STANDARD", "INTERNAL_TRANSFER"] = "STANDARD"
    transfer_pair_id: str | None = None

    @property
    def period_ym(self) -> str:
        return self.booking_date.strftime("%Y-%m")


class LedgerEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_id: str
    doc_type: Literal["INVOICE", "CREDIT_NOTE", "PAYMENT", "EXPENSE", "REVENUE"] = "INVOICE"
    account_id: str
    booking_date: date
    due_date: date | None = None
    payment_date: date | None = None
    amount: StrictMoney  # Signed: >0 inflow/revenue, <0 outflow/expense
    amount_cents: int
    currency: str = "EUR"
    po_number: str = ""
    po_amount: OptionalStrictMoney = None
    invoice_ref: str = ""
    payment_ref: str = ""
    vendor_raw: str = ""
    vendor_key: str = "UNKNOWN"
    vendor_group: str = "UNKNOWN"
    department_id: str = "UNASSIGNED"
    department_name: str = "Unassigned"
    payment_method: Literal["BANK", "CASH", "CARD", "SEPA_BATCH"] = "BANK"
    batch_ref: str = ""
    source_file: str = ""
    is_sentinel: bool = False
    classification: Literal["STANDARD", "RECON_OPT_OUT_CASH", "INTERNAL_TRANSFER"] = "STANDARD"

    @property
    def period_ym(self) -> str:
        return self.booking_date.strftime("%Y-%m")


class BudgetMonthlyRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    year_month: str  # YYYY-MM
    department_id: str
    department_name: str
    budget_amount: StrictMoney
    budget_cents: int
    currency: str = "EUR"


class QuarantineRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quarantine_id: str
    source_file: str
    source_format: str
    row_number: int
    reason_code: str
    reason_detail: str
    raw_payload_json: str


ReconStatus = Literal[
    "MATCHED",
    "MATCHED_ALIAS",
    "MATCHED_BATCH_1_TO_N",
    "MATCHED_INSTALLMENTS_N_TO_1",
    "RECON_OPT_OUT_CASH",
    "INTERNAL_TRANSFER",
    "DUPLICATE",
    "CURRENCY_MISMATCH",
    "AMOUNT_MISMATCH",
    "PARTIAL_PAYMENT",
    "WRONG_PAYEE",
    "LATE_PAYMENT",
    "MISSING_BANK_TXN",
    "UNMATCHED_BANK_TXN",
]


class ReconBridge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bridge_id: str
    status: ReconStatus
    ledger_entry_ids: list[str] = Field(default_factory=list)
    bank_txn_ids: list[str] = Field(default_factory=list)
    ledger_amount: StrictMoney = Decimal("0.00")
    bank_amount: StrictMoney = Decimal("0.00")
    delta_amount: StrictMoney = Decimal("0.00")
    currency: str = "EUR"
    period_ym: str = ""
    rule_applied: str = ""
    notes: str = ""


class ControlFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding_id: str
    rule_id: str
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    category: Literal["LEDGER_CONTROL", "SPEND_AUDIT"]
    entity_id: str
    vendor_key: str = "UNKNOWN"
    department_name: str = "Unassigned"
    period_ym: str = ""
    amount: StrictMoney = Decimal("0.00")
    currency: str = "EUR"
    potential_recovery: StrictMoney = Decimal("0.00")
    is_sentinel: bool = False
    detail: str


CaseStatus = Literal["open", "in_review", "pending_approval", "resolved", "dismissed"]


class ExceptionCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    source_ref_id: str
    case_type: str
    status: CaseStatus = "open"
    version: int = 1
    severity: Literal["HIGH", "MEDIUM", "LOW"] = "MEDIUM"
    amount: StrictMoney = Decimal("0.00")
    currency: str = "EUR"
    vendor_key: str = "UNKNOWN"
    summary: str
    proposer: str | None = None
    approver: str | None = None
    resolution_note: str = ""
    created_at: str = ""
    updated_at: str = ""


class PublicPaymentRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payment_id: str
    voucher_number: str = ""
    amount: StrictMoney
    amount_cents: int
    check_date: date
    department_name: str = "UNASSIGNED"
    contract_number: str = ""
    vendor_name: str
    vendor_key: str
    is_statutory: bool = False
    is_sentinel: bool = False
    source_file: str = ""
