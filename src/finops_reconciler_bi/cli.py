"""Command-line interface (`finops-bi`): run, audit-public, compare-naive, selftest, close-month, serve."""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from finops_reconciler_bi.bench.compare import run_naive_vs_verified_comparison
from finops_reconciler_bi.bench.selftest import run_selftest
from finops_reconciler_bi.config import AppConfig
from finops_reconciler_bi.controls.ledger_controls import run_ledger_controls
from finops_reconciler_bi.controls.spend_audit import SpendAuditSummary, run_public_spend_audit
from finops_reconciler_bi.domain.models import BankStatementHeader, QuarantineRow
from finops_reconciler_bi.domain.money import quantize_cents
from finops_reconciler_bi.errors import FinOpsError
from finops_reconciler_bi.ingest.camt053 import parse_camt053_file
from finops_reconciler_bi.ingest.norma43 import parse_norma43_file
from finops_reconciler_bi.ingest.sign_detector import deduplicate_bank_transactions
from finops_reconciler_bi.ingest.tabular_contract import (
    ingest_bank_tabular_file,
    ingest_budget_file,
    ingest_ledger_file,
    ingest_public_payments_file,
)
from finops_reconciler_bi.reconcile.matcher import reconcile_ledger_and_bank
from finops_reconciler_bi.reporting.diagnostic_memo import generate_diagnostic_memo
from finops_reconciler_bi.reporting.excel_exporter import export_finops_workbook
from finops_reconciler_bi.warehouse.case_workflow import CaseWorkflowService
from finops_reconciler_bi.warehouse.semantic_layer import verify_duckdb_parquet_parity
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse

REPO_ROOT = Path(__file__).resolve().parents[2]


def _remove_sqlite_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()


def _resolve_default_suite_dir() -> Path:
    primary = REPO_ROOT / "data" / "spanish_bank_suite"
    if primary.exists():
        return primary
    return REPO_ROOT / "tests" / "fixtures" / "spanish_bank_suite"


def _resolve_public_datasets(
    sample_csv: Path | None = None,
    socrata_json: Path | None = None,
) -> tuple[Path | None, Path | None]:
    csv_p = sample_csv
    if csv_p is None:
        cand = REPO_ROOT / "data" / "cache" / "chicago_payments_sample.csv"
        fx = REPO_ROOT / "tests" / "fixtures" / "chicago_sample_offline.csv"
        csv_p = cand if cand.exists() else (fx if fx.exists() else None)

    soc_p = socrata_json
    if soc_p is None:
        cand = REPO_ROOT / "data" / "cache" / "chicago_socrata_live_50.json"
        fx = REPO_ROOT / "tests" / "fixtures" / "chicago_socrata_live_20.json"
        soc_p = cand if cand.exists() else (fx if fx.exists() else None)

    return (csv_p, soc_p)


def run_public_audit_pipeline(
    *,
    sample_csv: Path | None = None,
    socrata_json: Path | None = None,
) -> tuple[SpendAuditSummary, list[QuarantineRow]]:
    csv_p, soc_p = _resolve_public_datasets(sample_csv, socrata_json)
    all_payments = []
    all_quarantine: list[QuarantineRow] = []

    if csv_p is not None and csv_p.exists():
        p1, q1 = ingest_public_payments_file(csv_p)
        all_payments.extend(p1)
        all_quarantine.extend(q1)
    if soc_p is not None and soc_p.exists():
        p2, q2 = ingest_public_payments_file(soc_p)
        all_payments.extend(p2)
        all_quarantine.extend(q2)

    summary = run_public_spend_audit(all_payments, all_quarantine)
    return (summary, all_quarantine)


def run_end_to_end_pipeline(
    *,
    suite_dir: Path | None = None,
    db_path: Path | str = "outputs/finops_star.sqlite",
    parquet_dir: Path | str = "outputs/star_parquet",
    xlsx_path: Path | str | None = "outputs/finops_reconciler_bi.xlsx",
    memo_path: Path | str | None = "outputs/diagnostico_ejecutivo.md",
    reset_db: bool = False,
    include_public_audit: bool = True,
    config: AppConfig | None = None,
) -> dict[str, Any]:
    """Execute full FinOps ingestion, 3-way reconciliation, C1-C8, SA1-SA6, Star Schema, Parquet & reports."""
    cfg = config or AppConfig()
    sdir = suite_dir or _resolve_default_suite_dir()
    db_p = Path(db_path)
    if reset_db:
        _remove_sqlite_files(db_p)

    headers: list[BankStatementHeader] = []
    bank_batches = []
    all_quarantine: list[QuarantineRow] = []

    # 1. Spanish Norma 43 statement
    n43_file = sdir / "bank_santander_mar2026.n43"
    if n43_file.exists():
        h_n43, t_n43 = parse_norma43_file(n43_file, verify_checksum=True)
        headers.extend(h_n43)
        bank_batches.append(t_n43)

    # 2. SEPA CAMT.053 XML statement
    camt_file = sdir / "bank_caixabank_sepa_mar2026.xml"
    if camt_file.exists():
        h_camt, t_camt = parse_camt053_file(
            camt_file, verify_balance=True, local_timezone=cfg.local_timezone
        )
        headers.extend(h_camt)
        bank_batches.append(t_camt)

    # 3. BBVA CSV statements (overlapping part 1 + part 2 with sign convention + quarantine row)
    bbva_batches = []
    for fname in ("bank_bbva_csv_part1.csv", "bank_bbva_csv_part2_overlap.csv"):
        fpath = sdir / fname
        if fpath.exists():
            txns_csv, q_csv = ingest_bank_tabular_file(
                fpath, local_timezone=cfg.local_timezone
            )
            bbva_batches.append(txns_csv)
            all_quarantine.extend(q_csv)

    if bbva_batches:
        bbva_unique, _ = deduplicate_bank_transactions(bbva_batches, enable_overlap_dedup=True)
        bbva_acct = "ES-BBVA-0182-9001"
        bbva_iban = "ES1201820001000000009001"
        bbva_ccy = "EUR"
        bbva_open = Decimal("10000.00")
        bbva_net = sum((t.amount for t in bbva_unique), Decimal("0.00"))
        bbva_close = quantize_cents(bbva_open + bbva_net)
        manifest_path = sdir / "suite_manifest.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            bbva_meta = manifest.get("bbva_csv_balances")
            if isinstance(bbva_meta, dict):
                bbva_acct = str(bbva_meta.get("account_id", bbva_acct))
                bbva_iban = str(bbva_meta.get("iban", bbva_iban))
                bbva_ccy = str(bbva_meta.get("currency", bbva_ccy))
                bbva_open = quantize_cents(str(bbva_meta.get("opening_balance", bbva_open)))
                bbva_close = quantize_cents(str(bbva_meta.get("closing_balance", bbva_close)))
        headers.append(
            BankStatementHeader(
                account_id=bbva_acct,
                iban=bbva_iban,
                currency=bbva_ccy,
                opening_balance=bbva_open,
                closing_balance=bbva_close,
                total_debits=quantize_cents(sum((-t.amount for t in bbva_unique if t.amount < 0), Decimal("0.00"))),
                total_credits=quantize_cents(sum((t.amount for t in bbva_unique if t.amount > 0), Decimal("0.00"))),
                debit_count=sum(1 for t in bbva_unique if t.amount < 0),
                credit_count=sum(1 for t in bbva_unique if t.amount > 0),
                source_format="csv",
                source_file="bank_bbva_csv_merged",
                checksum_verified=quantize_cents(bbva_open + bbva_net) == bbva_close,
            )
        )
        bank_batches.extend(bbva_batches)

    unique_bank_txns, overlap_skipped = deduplicate_bank_transactions(
        bank_batches, enable_overlap_dedup=True
    )

    # 4. ERP Ledger (prefer Excel .xlsx, fallback .csv)
    ledger_xlsx = sdir / "erp_ledger_mar2026.xlsx"
    ledger_csv = sdir / "erp_ledger_mar2026.csv"
    ledger_path = ledger_xlsx if ledger_xlsx.exists() else ledger_csv
    ledger_entries, q_ledger = ingest_ledger_file(ledger_path, local_timezone=cfg.local_timezone)
    all_quarantine.extend(q_ledger)

    # 5. Monthly Budget
    budget_path = sdir / "budget_monthly_2026.csv"
    budgets, q_budget = ingest_budget_file(budget_path)
    all_quarantine.extend(q_budget)

    # 6. Three-way reconciliation + C1-C8 controls
    classified_entries, classified_txns, bridges = reconcile_ledger_and_bank(
        ledger_entries,
        unique_bank_txns,
        recon_tolerance_pct=cfg.recon_tolerance_pct,
        recon_tolerance_min=cfg.recon_tolerance_min,
        recon_window_days=cfg.recon_window_days,
        transfer_window_days=cfg.transfer_window_days,
    )
    ledger_findings = run_ledger_controls(
        classified_entries,
        bridges,
        po_tolerance_pct=cfg.po_tolerance_pct,
    )

    # 7. Real Public Spend Audit (Chicago)
    spend_audit: SpendAuditSummary | None = None
    if include_public_audit:
        spend_audit, pub_quarantine = run_public_audit_pipeline()
        all_quarantine.extend(pub_quarantine)

    # 8. Build SQLite Star Schema + seed SoD cases + export Parquet + verify DuckDB parity
    wh = StarWarehouse(db_p)
    try:
        wh.upsert_bank_headers(headers)
        wh.upsert_bank_movements(classified_txns)
        wh.upsert_ledger_entries(classified_entries)
        wh.upsert_budgets(budgets)
        wh.replace_reconciliation_bridges(bridges)
        wh.upsert_findings(ledger_findings)
        if spend_audit is not None:
            wh.upsert_findings(spend_audit.findings)
        wh.upsert_quarantine(all_quarantine)

        case_svc = CaseWorkflowService(wh)
        cases = case_svc.seed_from_breaks_and_findings(bridges, ledger_findings)

        pq_res = wh.export_to_parquet(parquet_dir)
        parity = verify_duckdb_parquet_parity(wh, parquet_dir)

        if xlsx_path:
            export_finops_workbook(wh, xlsx_path, spend_audit=spend_audit, duckdb_parity=parity)
        if memo_path:
            generate_diagnostic_memo(wh, memo_path, spend_audit=spend_audit, duckdb_parity=parity)
    finally:
        wh.close()

    return {
        "db_path": str(db_p),
        "parquet_dir": str(parquet_dir),
        "xlsx_path": str(xlsx_path) if xlsx_path else None,
        "memo_path": str(memo_path) if memo_path else None,
        "bank_txns_loaded": len(classified_txns),
        "overlap_duplicates_skipped": overlap_skipped,
        "ledger_entries_loaded": len(classified_entries),
        "bridges_total": len(bridges),
        "ledger_findings_total": len(ledger_findings),
        "sod_cases_seeded": len(cases),
        "quarantine_total": len(all_quarantine),
        "parquet_export": pq_res,
        "duckdb_parity": parity,
        "public_spend_audit": spend_audit.to_dict() if spend_audit else None,
    }


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        result = run_end_to_end_pipeline(
            suite_dir=Path(args.suite_dir) if args.suite_dir else None,
            db_path=args.db,
            parquet_dir=args.parquet_dir,
            xlsx_path=args.xlsx,
            memo_path=args.memo,
            reset_db=args.reset_db,
            include_public_audit=not args.skip_public,
        )
    except FinOpsError as exc:
        print(json.dumps(exc.to_envelope(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["duckdb_parity"]["parity_ok"] else 1


def _cmd_audit_public(args: argparse.Namespace) -> int:
    try:
        summary, quar = run_public_audit_pipeline(
            sample_csv=Path(args.csv) if args.csv else None,
            socrata_json=Path(args.socrata) if args.socrata else None,
        )
    except FinOpsError as exc:
        print(json.dumps(exc.to_envelope(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 1
    payload = {
        "summary": summary.to_dict(),
        "quarantine_sample": [q.model_dump(mode="json") for q in quar[:20]],
        "top_findings": [f.model_dump(mode="json") for f in summary.findings[:50]],
    }
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary.to_dict(), indent=2, ensure_ascii=False))
    return 0


def _cmd_compare_naive(args: argparse.Namespace) -> int:
    report = run_naive_vs_verified_comparison()
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"Clean sanity: naive_ok={report['clean_sanity']['naive_ok']} | "
        f"verified_ok={report['clean_sanity']['verified_ok']}"
    )
    print(
        f"15 escenarios reales: Naive={report['naive_passed_count']}/15 | "
        f"Verificado={report['verified_passed_count']}/15 | "
        f"Distorsion evitada: {report['total_eur_distortion_avoided']} EUR + "
        f"{report['total_usd_distortion_avoided']} USD"
    )
    for sc in report["scenarios"]:
        print(
            f"  [{sc['id']}] naive={'OK' if sc['naive_passed'] else 'FAIL'} | "
            f"ver={'OK' if sc['verified_passed'] else 'FAIL'} | "
            f"evitado={sc['financial_distortion_avoided']} {sc['currency']} | {sc['scenario']}"
        )
    return 0 if report["verified_passed_count"] == report["total_scenarios"] else 1


def _cmd_selftest(args: argparse.Namespace) -> int:
    report = run_selftest()
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"Selftest mutacion: baseline_leaks={report['baseline_leaks_total']} | "
        f"mutants_killed={report['mutants_killed']}/{report['total_guards']} | "
        f"ast_iterrows_violations={len(report['ast_iterrows_check']['iterrows_violations'])} "
        f"(files={report['ast_iterrows_check']['files_scanned']})"
    )
    for g in report["guards"]:
        status = "KILLED" if g["killed"] else "SURVIVED"
        print(
            f"  - {g['guard']}: baseline={g['baseline_leaks']}, mutant={g['mutant_leaks']} -> {status}"
        )
    return 0 if report["passed"] else 1


def _cmd_close_month(args: argparse.Namespace) -> int:
    wh = StarWarehouse(args.db)
    try:
        rec = wh.close_period(args.period, closed_by=args.closed_by)
        integrity = wh.verify_period_close_integrity(args.period)
        pq_res = wh.export_to_parquet(args.parquet_dir) if args.parquet_dir else None
        if args.xlsx:
            parity = (
                verify_duckdb_parquet_parity(wh, args.parquet_dir) if args.parquet_dir else None
            )
            export_finops_workbook(wh, args.xlsx, spend_audit=None, duckdb_parity=parity)
        print(
            json.dumps(
                {
                    "period_close": rec.to_dict(),
                    "integrity": integrity,
                    "parquet_refreshed": bool(pq_res and pq_res["counts_match"]),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    except FinOpsError as exc:
        print(json.dumps(exc.to_envelope(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        wh.close()


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from finops_reconciler_bi.api.app import create_app

    cfg = AppConfig(db_path=Path(args.db))
    app = create_app(config=cfg)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="finops-bi",
        description="Motor FinOps de conciliacion 3 vias, auditoria de gasto y Star Schema BI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Ejecuta pipeline completo -> SQLite + Parquet + Excel + Memo.")
    p_run.add_argument("--suite-dir", default=None, help="Directorio de extractos bancarios/ERP.")
    p_run.add_argument("--db", default="outputs/finops_star.sqlite", help="Ruta SQLite Star Schema.")
    p_run.add_argument("--parquet-dir", default="outputs/star_parquet", help="Directorio Parquet.")
    p_run.add_argument("--xlsx", default="outputs/finops_reconciler_bi.xlsx", help="Ruta Excel 7 hojas.")
    p_run.add_argument("--memo", default="outputs/diagnostico_ejecutivo.md", help="Ruta memo Markdown.")
    p_run.add_argument("--reset-db", action="store_true", help="Recrea la base SQLite desde cero.")
    p_run.add_argument("--skip-public", action="store_true", help="Omitir auditoria publica Chicago.")
    p_run.set_defaults(func=_cmd_run)

    p_pub = sub.add_parser("audit-public", help="Auditoria vectorizada SA1-SA6 sobre pagos reales Chicago.")
    p_pub.add_argument("--csv", default=None, help="Ruta CSV pagos Chicago.")
    p_pub.add_argument("--socrata", default=None, help="Ruta JSON muestra Socrata s4vu-giwb.")
    p_pub.add_argument("--out", default=None, help="Ruta JSON salida detallada.")
    p_pub.set_defaults(func=_cmd_audit_public)

    p_cmp = sub.add_parser("compare-naive", help="Compara script ingenuo vs sistema verificado en 15 escenarios.")
    p_cmp.add_argument("--out", default=None, help="Ruta JSON salida comparativa.")
    p_cmp.set_defaults(func=_cmd_compare_naive)

    p_self = sub.add_parser("selftest", help="Ejecuta 12 mutantes de guardas + chequeo AST 0 iterrows.")
    p_self.add_argument("--out", default=None, help="Ruta JSON reporte selftest.")
    p_self.set_defaults(func=_cmd_selftest)

    p_close = sub.add_parser("close-month", help="Sella un periodo contable con SHA-256 (D56).")
    p_close.add_argument("--period", required=True, help="Periodo YYYY-MM a cerrar (ej. 2026-03).")
    p_close.add_argument("--closed-by", default="controller", help="Responsable del cierre.")
    p_close.add_argument("--db", default="outputs/finops_star.sqlite", help="Ruta SQLite Star Schema.")
    p_close.add_argument("--parquet-dir", default="outputs/star_parquet", help="Refrescar Parquet tras cierre.")
    p_close.add_argument("--xlsx", default="outputs/finops_reconciler_bi.xlsx", help="Refrescar Excel tras cierre.")
    p_close.set_defaults(func=_cmd_close_month)

    p_srv = sub.add_parser("serve", help="Inicia API FastAPI local.")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)
    p_srv.add_argument("--db", default="outputs/finops_star.sqlite")
    p_srv.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    code = args.func(args)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
