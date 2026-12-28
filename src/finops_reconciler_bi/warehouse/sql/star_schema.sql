-- =============================================================================
-- finops-reconciler-bi — Star Schema DDL (SQLite + DuckDB/Parquet compatible)
-- All monetary quantities stored as exact integer cents (no IEEE-754 float).
-- =============================================================================

-- DIMENSIONS ------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dim_date (
    date_key TEXT PRIMARY KEY,          -- YYYY-MM-DD
    year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    day INTEGER NOT NULL,
    year_month TEXT NOT NULL,           -- YYYY-MM
    quarter TEXT NOT NULL,              -- YYYY-Q1..Q4
    day_of_week INTEGER NOT NULL        -- 0=Mon..6=Sun
);

CREATE TABLE IF NOT EXISTS dim_vendor (
    vendor_key TEXT PRIMARY KEY,
    vendor_group TEXT NOT NULL,
    display_name TEXT NOT NULL,
    is_statutory INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dim_account (
    account_id TEXT PRIMARY KEY,
    iban TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'EUR',
    source_format TEXT NOT NULL DEFAULT '',
    opening_balance_cents INTEGER NOT NULL DEFAULT 0,
    closing_balance_cents INTEGER NOT NULL DEFAULT 0,
    checksum_verified INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS dim_department (
    department_id TEXT PRIMARY KEY,
    department_name TEXT NOT NULL
);

-- FACTS (5 FACT TABLES) -------------------------------------------------------

CREATE TABLE IF NOT EXISTS fact_ledger_entries (
    entry_id TEXT PRIMARY KEY,
    doc_type TEXT NOT NULL,
    account_id TEXT NOT NULL,
    booking_date TEXT NOT NULL,
    due_date TEXT,
    payment_date TEXT,
    period_ym TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    po_number TEXT NOT NULL DEFAULT '',
    po_amount_cents INTEGER,
    invoice_ref TEXT NOT NULL DEFAULT '',
    payment_ref TEXT NOT NULL DEFAULT '',
    vendor_key TEXT NOT NULL,
    vendor_group TEXT NOT NULL,
    department_id TEXT NOT NULL,
    payment_method TEXT NOT NULL,
    batch_ref TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT 'STANDARD',
    is_sentinel INTEGER NOT NULL DEFAULT 0,
    source_file TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (booking_date) REFERENCES dim_date(date_key),
    FOREIGN KEY (vendor_key) REFERENCES dim_vendor(vendor_key),
    FOREIGN KEY (account_id) REFERENCES dim_account(account_id),
    FOREIGN KEY (department_id) REFERENCES dim_department(department_id)
);

CREATE TABLE IF NOT EXISTS fact_bank_movements (
    txn_id TEXT PRIMARY KEY,
    dedup_key TEXT NOT NULL UNIQUE,
    account_id TEXT NOT NULL,
    booking_date TEXT NOT NULL,
    value_date TEXT,
    period_ym TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    direction TEXT NOT NULL,
    bank_ref TEXT NOT NULL DEFAULT '',
    end_to_end_id TEXT NOT NULL DEFAULT '',
    counterparty_raw TEXT NOT NULL DEFAULT '',
    vendor_key TEXT NOT NULL,
    vendor_group TEXT NOT NULL,
    concept TEXT NOT NULL DEFAULT '',
    source_format TEXT NOT NULL,
    source_file TEXT NOT NULL DEFAULT '',
    raw_timestamp_utc TEXT,
    classification TEXT NOT NULL DEFAULT 'STANDARD',
    transfer_pair_id TEXT,
    FOREIGN KEY (booking_date) REFERENCES dim_date(date_key),
    FOREIGN KEY (vendor_key) REFERENCES dim_vendor(vendor_key),
    FOREIGN KEY (account_id) REFERENCES dim_account(account_id)
);

CREATE TABLE IF NOT EXISTS fact_reconciliation_bridges (
    bridge_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    ledger_entry_ids_json TEXT NOT NULL DEFAULT '[]',
    bank_txn_ids_json TEXT NOT NULL DEFAULT '[]',
    ledger_amount_cents INTEGER NOT NULL DEFAULT 0,
    bank_amount_cents INTEGER NOT NULL DEFAULT 0,
    delta_amount_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'EUR',
    period_ym TEXT NOT NULL DEFAULT '',
    rule_applied TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT ''
);

-- Monthly grain fact table: MUST be joined against pre-aggregated monthly actuals (anti-fan-out)
-- month_start_date (YYYY-MM-01) links 1:N to dim_date(date_key) cleanly in Power BI Desktop.
CREATE TABLE IF NOT EXISTS fact_budget_monthly (
    year_month TEXT NOT NULL,
    month_start_date TEXT NOT NULL,
    department_id TEXT NOT NULL,
    budget_cents INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'EUR',
    PRIMARY KEY (year_month, department_id, currency),
    FOREIGN KEY (month_start_date) REFERENCES dim_date(date_key),
    FOREIGN KEY (department_id) REFERENCES dim_department(department_id)
);

CREATE TABLE IF NOT EXISTS fact_spend_audit_findings (
    finding_id TEXT PRIMARY KEY,
    rule_id TEXT NOT NULL,
    severity TEXT NOT NULL,
    category TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    vendor_key TEXT NOT NULL,
    department_name TEXT NOT NULL,
    period_ym TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'EUR',
    potential_recovery_cents INTEGER NOT NULL DEFAULT 0,
    is_sentinel INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT ''
);

-- GOVERNANCE, QUARANTINE, PERIOD CLOSE & SOD WORKFLOW -------------------------

CREATE TABLE IF NOT EXISTS quarantine_records (
    quarantine_id TEXT PRIMARY KEY,
    source_file TEXT NOT NULL,
    source_format TEXT NOT NULL,
    row_number INTEGER NOT NULL,
    reason_code TEXT NOT NULL,
    reason_detail TEXT NOT NULL,
    raw_payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS period_closes (
    period_ym TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    closed_by TEXT NOT NULL,
    closed_at TEXT NOT NULL,
    ledger_count INTEGER NOT NULL,
    bank_count INTEGER NOT NULL,
    total_inflows_cents INTEGER NOT NULL,
    total_outflows_cents INTEGER NOT NULL,
    net_cash_cents INTEGER NOT NULL,
    fingerprint_sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exception_cases (
    case_id TEXT PRIMARY KEY,
    source_ref_id TEXT NOT NULL,
    case_type TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    severity TEXT NOT NULL,
    amount_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'EUR',
    vendor_key TEXT NOT NULL DEFAULT 'UNKNOWN',
    summary TEXT NOT NULL,
    proposer TEXT,
    approver TEXT,
    resolution_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS case_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    actor TEXT NOT NULL,
    version_after INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (case_id) REFERENCES exception_cases(case_id)
);

CREATE INDEX IF NOT EXISTS idx_ledger_period_dept ON fact_ledger_entries(period_ym, department_id);
CREATE INDEX IF NOT EXISTS idx_bank_period_acct ON fact_bank_movements(period_ym, account_id);
CREATE INDEX IF NOT EXISTS idx_bridges_status ON fact_reconciliation_bridges(status);
CREATE INDEX IF NOT EXISTS idx_cases_status ON exception_cases(status);
