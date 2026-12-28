-- =============================================================================
-- finops-reconciler-bi — Governed Semantic Layer SQL Views
-- Rules enforced outside BI visual layer:
--   1. Internal transfers (D23) excluded from operating inflows & outflows.
--   2. Sentinel placeholders (SA6) excluded from operating actuals.
--   3. Budget vs Actual aggregates daily ledger entries to (year_month, department_id)
--      BEFORE joining monthly budget (ZERO fan-out).
-- =============================================================================

DROP VIEW IF EXISTS v_executive_kpis;
CREATE VIEW v_executive_kpis AS
WITH periods AS (
    SELECT DISTINCT period_ym FROM fact_bank_movements
    UNION
    SELECT DISTINCT period_ym FROM fact_ledger_entries
    UNION
    SELECT DISTINCT year_month AS period_ym FROM fact_budget_monthly
),
bank_agg AS (
    SELECT
        period_ym,
        COUNT(*) AS total_bank_txns,
        SUM(CASE WHEN classification = 'INTERNAL_TRANSFER' THEN 1 ELSE 0 END) AS internal_transfer_txns,
        SUM(CASE WHEN classification != 'INTERNAL_TRANSFER' AND amount_cents > 0 THEN amount_cents ELSE 0 END) AS operating_inflows_cents,
        SUM(CASE WHEN classification != 'INTERNAL_TRANSFER' AND amount_cents < 0 THEN -amount_cents ELSE 0 END) AS operating_outflows_cents,
        SUM(CASE WHEN classification = 'INTERNAL_TRANSFER' AND amount_cents < 0 THEN -amount_cents ELSE 0 END) AS excluded_internal_transfers_cents
    FROM fact_bank_movements
    GROUP BY period_ym
),
ledger_agg AS (
    SELECT
        period_ym,
        COUNT(*) AS total_ledger_entries,
        SUM(
            CASE
                WHEN classification = 'RECON_OPT_OUT_CASH'
                 AND is_sentinel = 0
                 AND amount_cents < 0
                 AND doc_type IN ('INVOICE', 'EXPENSE')
                THEN -amount_cents
                ELSE 0
            END
        ) AS cash_opt_out_spend_cents,
        SUM(
            CASE
                WHEN classification != 'INTERNAL_TRANSFER'
                 AND is_sentinel = 0
                 AND amount_cents < 0
                 AND doc_type IN ('INVOICE', 'EXPENSE')
                THEN -amount_cents
                ELSE 0
            END
        ) AS operating_ledger_spend_cents
    FROM fact_ledger_entries
    GROUP BY period_ym
),
bridge_agg AS (
    SELECT
        period_ym,
        COUNT(*) AS total_bridges,
        SUM(CASE WHEN status IN ('MATCHED', 'MATCHED_ALIAS', 'MATCHED_BATCH_1_TO_N', 'MATCHED_INSTALLMENTS_N_TO_1', 'RECON_OPT_OUT_CASH', 'INTERNAL_TRANSFER') THEN 1 ELSE 0 END) AS clean_bridges,
        SUM(CASE WHEN status NOT IN ('MATCHED', 'MATCHED_ALIAS', 'MATCHED_BATCH_1_TO_N', 'MATCHED_INSTALLMENTS_N_TO_1', 'RECON_OPT_OUT_CASH', 'INTERNAL_TRANSFER') THEN 1 ELSE 0 END) AS break_bridges,
        SUM(
            CASE
                WHEN status IN ('WRONG_PAYEE', 'CURRENCY_MISMATCH') THEN
                    CASE WHEN bank_amount_cents != 0 THEN ABS(bank_amount_cents) ELSE ABS(ledger_amount_cents) END
                WHEN status NOT IN ('MATCHED', 'MATCHED_ALIAS', 'MATCHED_BATCH_1_TO_N', 'MATCHED_INSTALLMENTS_N_TO_1', 'RECON_OPT_OUT_CASH', 'INTERNAL_TRANSFER') THEN
                    ABS(delta_amount_cents)
                ELSE 0
            END
        ) AS break_exposure_cents
    FROM fact_reconciliation_bridges
    GROUP BY period_ym
)
SELECT
    p.period_ym,
    COALESCE(b.total_bank_txns, 0) AS total_bank_txns,
    COALESCE(l.total_ledger_entries, 0) AS total_ledger_entries,
    COALESCE(b.operating_inflows_cents, 0) AS operating_inflows_cents,
    COALESCE(b.operating_outflows_cents, 0) AS operating_outflows_cents,
    COALESCE(b.operating_inflows_cents, 0) - COALESCE(b.operating_outflows_cents, 0) AS net_operating_cash_cents,
    COALESCE(b.excluded_internal_transfers_cents, 0) AS excluded_internal_transfers_cents,
    COALESCE(l.cash_opt_out_spend_cents, 0) AS cash_opt_out_spend_cents,
    COALESCE(l.operating_ledger_spend_cents, 0) AS operating_ledger_spend_cents,
    COALESCE(br.total_bridges, 0) AS total_bridges,
    COALESCE(br.clean_bridges, 0) AS clean_bridges,
    COALESCE(br.break_bridges, 0) AS break_bridges,
    COALESCE(br.break_exposure_cents, 0) AS break_exposure_cents
FROM periods p
LEFT JOIN bank_agg b ON p.period_ym = b.period_ym
LEFT JOIN ledger_agg l ON p.period_ym = l.period_ym
LEFT JOIN bridge_agg br ON p.period_ym = br.period_ym
ORDER BY p.period_ym;

-- Anti-fan-out monthly Budget vs Actual view (pre-aggregates ledger by month, dept AND currency)
DROP VIEW IF EXISTS v_budget_vs_actual_monthly;
CREATE VIEW v_budget_vs_actual_monthly AS
WITH actual_monthly AS (
    SELECT
        period_ym AS year_month,
        department_id,
        currency,
        COUNT(*) AS tx_count,
        SUM(-amount_cents) AS actual_spend_cents
    FROM fact_ledger_entries
    WHERE classification != 'INTERNAL_TRANSFER'
      AND is_sentinel = 0
      AND amount_cents < 0
      AND doc_type IN ('INVOICE', 'EXPENSE')
    GROUP BY period_ym, department_id, currency
),
combined_keys AS (
    SELECT year_month, department_id, currency FROM fact_budget_monthly
    UNION
    SELECT year_month, department_id, currency FROM actual_monthly
)
SELECT
    k.year_month,
    k.department_id,
    COALESCE(d.department_name, k.department_id) AS department_name,
    k.currency AS currency,
    COALESCE(b.budget_cents, 0) AS budget_cents,
    COALESCE(a.actual_spend_cents, 0) AS actual_spend_cents,
    COALESCE(b.budget_cents, 0) - COALESCE(a.actual_spend_cents, 0) AS variance_cents,
    COALESCE(a.tx_count, 0) AS tx_count,
    CASE WHEN b.budget_cents IS NULL THEN 0 ELSE 1 END AS has_budget,
    CASE WHEN a.actual_spend_cents IS NULL THEN 0 ELSE 1 END AS has_actuals
FROM combined_keys k
LEFT JOIN fact_budget_monthly b
    ON k.year_month = b.year_month
   AND k.department_id = b.department_id
   AND k.currency = b.currency
LEFT JOIN actual_monthly a
    ON k.year_month = a.year_month
   AND k.department_id = a.department_id
   AND k.currency = a.currency
LEFT JOIN dim_department d
    ON k.department_id = d.department_id
ORDER BY k.year_month, k.department_id, k.currency;

-- Cash bridge per bank account: opening + inflows - outflows == closing
DROP VIEW IF EXISTS v_cash_bridge;
CREATE VIEW v_cash_bridge AS
SELECT
    a.account_id,
    a.iban,
    a.currency,
    a.source_format,
    a.opening_balance_cents,
    COALESCE(SUM(CASE WHEN m.amount_cents > 0 THEN m.amount_cents ELSE 0 END), 0) AS total_inflows_cents,
    COALESCE(SUM(CASE WHEN m.amount_cents < 0 THEN -m.amount_cents ELSE 0 END), 0) AS total_outflows_cents,
    COALESCE(SUM(CASE WHEN m.classification = 'INTERNAL_TRANSFER' AND m.amount_cents > 0 THEN m.amount_cents ELSE 0 END), 0) AS transfer_inflows_cents,
    COALESCE(SUM(CASE WHEN m.classification = 'INTERNAL_TRANSFER' AND m.amount_cents < 0 THEN -m.amount_cents ELSE 0 END), 0) AS transfer_outflows_cents,
    a.opening_balance_cents + COALESCE(SUM(m.amount_cents), 0) AS computed_closing_cents,
    a.closing_balance_cents AS reported_closing_cents,
    (a.opening_balance_cents + COALESCE(SUM(m.amount_cents), 0)) - a.closing_balance_cents AS balance_diff_cents,
    a.checksum_verified
FROM dim_account a
LEFT JOIN fact_bank_movements m ON a.account_id = m.account_id
GROUP BY
    a.account_id, a.iban, a.currency, a.source_format,
    a.opening_balance_cents, a.closing_balance_cents, a.checksum_verified
ORDER BY a.account_id;

-- Open exceptions queue with SoD metadata
DROP VIEW IF EXISTS v_open_exceptions_queue;
CREATE VIEW v_open_exceptions_queue AS
SELECT
    case_id,
    source_ref_id,
    case_type,
    status,
    version,
    severity,
    amount_cents,
    currency,
    vendor_key,
    summary,
    proposer,
    approver,
    updated_at
FROM exception_cases
WHERE status IN ('open', 'in_review', 'pending_approval')
ORDER BY
    CASE severity WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 ELSE 3 END,
    ABS(amount_cents) DESC,
    case_id;

-- Spend audit & ledger controls summary by rule
DROP VIEW IF EXISTS v_spend_audit_summary;
CREATE VIEW v_spend_audit_summary AS
SELECT
    category,
    rule_id,
    currency,
    COUNT(*) AS finding_count,
    SUM(ABS(amount_cents)) AS total_flagged_cents,
    SUM(potential_recovery_cents) AS potential_recovery_cents
FROM fact_spend_audit_findings
GROUP BY category, rule_id, currency
ORDER BY category, rule_id;
