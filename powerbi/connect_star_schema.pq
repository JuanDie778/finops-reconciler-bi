// =============================================================================
// finops-reconciler-bi — Power Query (M) Connector for Power BI Desktop
// Usage:
//   1. Run: python -m finops_reconciler_bi.cli run --xlsx outputs/finops_reconciler_bi.xlsx --reset-db
//   2. In Power BI Desktop: Get Data -> Blank Query -> Advanced Editor
//   3. Paste this script, update ParquetFolderPath, and load each table into the Star Schema model.
// =============================================================================

let
    // Change this path to your local outputs/star_parquet directory
    ParquetFolderPath = "C:\path\to\finops-reconciler-bi\outputs\star_parquet",

    LoadParquetTable = (tableName as text) as table =>
        let
            fullPath = ParquetFolderPath & "\" & tableName & ".parquet",
            source   = Parquet.Document(File.Contents(fullPath), [Compression=null, LegacyColumnNameEncoding=false, MaxDepth=null])
        in
            source,

    StarSchemaTables = #table(
        {"TableName", "Role", "Data"},
        {
            {"dim_date",                    "Dimension", LoadParquetTable("dim_date")},
            {"dim_vendor",                  "Dimension", LoadParquetTable("dim_vendor")},
            {"dim_account",                 "Dimension", LoadParquetTable("dim_account")},
            {"dim_department",              "Dimension", LoadParquetTable("dim_department")},
            {"fact_ledger_entries",         "Fact",      LoadParquetTable("fact_ledger_entries")},
            {"fact_bank_movements",         "Fact",      LoadParquetTable("fact_bank_movements")},
            {"fact_reconciliation_bridges", "Fact",      LoadParquetTable("fact_reconciliation_bridges")},
            {"fact_budget_monthly",         "Fact",      LoadParquetTable("fact_budget_monthly")},
            {"fact_spend_audit_findings",   "Fact",      LoadParquetTable("fact_spend_audit_findings")},
            {"quarantine_records",          "Audit",     LoadParquetTable("quarantine_records")},
            {"period_closes",               "Audit",     LoadParquetTable("period_closes")}
        }
    )
in
    StarSchemaTables
