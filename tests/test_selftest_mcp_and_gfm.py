"""Tests for mutation selftest (12/12 + 0 iterrows AST), 15-scenario comparison, read-only MCP, CLI, and GFM docs."""

from __future__ import annotations

import ast
import inspect
import os
import re
import stat
from decimal import Decimal
from pathlib import Path

import pytest

from finops_reconciler_bi import errors
from finops_reconciler_bi.bench.compare import run_naive_vs_verified_comparison
from finops_reconciler_bi.bench.naive_baseline import naive_merge_overlapping_statements
from finops_reconciler_bi.bench.selftest import check_zero_iterrows_ast, run_selftest
from finops_reconciler_bi.cli import build_parser, run_end_to_end_pipeline
from finops_reconciler_bi.errors import (
    FinOpsError,
    err_bank_checksum_mismatch,
    err_bank_xml_security,
    err_case_conflict,
    err_invalid_api_key,
    err_invalid_payload,
    err_not_found,
    err_post_close_mutation,
    err_schema_header_drift,
    err_security_misconfigured,
    err_sod_violation,
)
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse

ROOT_DIR = Path(__file__).resolve().parents[1]
FIXTURES_SUITE = ROOT_DIR / "tests" / "fixtures" / "spanish_bank_suite"


def test_selftest_12_mutants_and_zero_iterrows_ast() -> None:
    ast_res = check_zero_iterrows_ast()
    assert ast_res["passed"] is True
    assert ast_res["iterrows_violations"] == []

    report = run_selftest()
    assert report["passed"] is True
    assert report["baseline_leaks_total"] == 0
    assert report["mutants_killed"] == 12
    assert report["total_guards"] == 12


def test_compare_naive_15_scenarios_and_clean_sanity() -> None:
    assert naive_merge_overlapping_statements([["a", "b"], ["a", "b", "c"]]) == ["a", "b", "a", "b", "c"]
    assert naive_merge_overlapping_statements([]) == []

    report = run_naive_vs_verified_comparison()
    assert report["clean_sanity"]["naive_ok"] is True
    assert report["clean_sanity"]["verified_ok"] is True
    assert report["total_scenarios"] == 15
    assert report["naive_passed_count"] == 0
    assert report["verified_passed_count"] == 15


def test_mcp_server_readonly_tools_and_zero_mutations(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from finops_reconciler_bi.mcp_server import (
        get_public_spend_findings,
        list_registered_tool_names,
        list_unreconciled_breaks,
        query_governed_kpis,
    )

    tool_names = list_registered_tool_names()
    assert tool_names == {
        "query_governed_kpis",
        "list_unreconciled_breaks",
        "get_public_spend_findings",
    }
    for name in tool_names:
        assert not any(
            bad in name for bad in ("write", "approve", "close", "delete", "mutate", "transition")
        )

    # Seed isolated DB offline and verify MCP tools read accurately on a genuinely READ-ONLY SQLite file
    db = tmp_path / "mcp_star.sqlite"
    pipeline_res = run_end_to_end_pipeline(
        suite_dir=FIXTURES_SUITE,
        db_path=db,
        parquet_dir=tmp_path / "pq",
        xlsx_path=None,
        memo_path=None,
        reset_db=True,
        include_public_audit=True,
    )
    wh_before = StarWarehouse(db)
    events_before = wh_before.conn.execute("SELECT COUNT(*) FROM case_events").fetchone()[0]
    closes_before = len(wh_before.list_period_closes())
    wh_before.close()

    # Remove WAL/SHM sidecars and mark the SQLite file strictly OS read-only (chmod 444)
    for sfx in ("-wal", "-shm"):
        sidecar = Path(f"{db}{sfx}")
        if sidecar.exists():
            sidecar.unlink()
    bytes_before = db.read_bytes()
    os.chmod(db, stat.S_IREAD)
    try:
        kpi_res = query_governed_kpis(str(db))
        assert kpi_res["read_only"] is True
        assert kpi_res["kpis"]["status"] == "OK"
        assert kpi_res["budget_vs_actual"]["total_budget"] == "25000.00"

        nd_res = query_governed_kpis(str(db), period_ym="2025-01")
        assert nd_res["kpis"]["status"] == "NO_DATA"

        br_res = list_unreconciled_breaks(str(db))
        assert br_res["read_only"] is True
        assert br_res["breaks_count"] > 0

        sa_res = get_public_spend_findings(str(db), rule_id="SA6", limit=5)
        assert sa_res["read_only"] is True
        assert sa_res["findings_returned"] == 1

        # Verify exact cent parity between SQL/MCP SA1+SA2 recovery and SpendAuditSummary
        sql_sa12_rec = sum(
            (
                Decimal(row["potential_recovery"])
                for row in sa_res["summary_by_rule"]
                if row["rule_id"] in ("SA1", "SA2")
            ),
            Decimal("0.00"),
        )
        expected_rec = Decimal(pipeline_res["public_spend_audit"]["potential_duplicate_recovery"])
        assert sql_sa12_rec == expected_rec
        assert db.read_bytes() == bytes_before
    finally:
        os.chmod(db, stat.S_IWRITE | stat.S_IREAD)

    # Confirm zero mutations
    wh_after = StarWarehouse(db)
    events_after = wh_after.conn.execute("SELECT COUNT(*) FROM case_events").fetchone()[0]
    closes_after = len(wh_after.list_period_closes())
    wh_after.close()
    assert events_after == events_before
    assert closes_after == closes_before

    # Nonexistent DB path returns clean read-only response without creating stray files
    missing_db = tmp_path / "does_not_exist.sqlite"
    assert query_governed_kpis(str(missing_db))["status"] == "NO_DATA"
    assert list_unreconciled_breaks(str(missing_db))["breaks_count"] == 0
    assert get_public_spend_findings(str(missing_db))["findings"] == []
    assert not missing_db.exists()


def test_cli_subcommands_offline(tmp_path: Path) -> None:
    parser = build_parser()
    db_path = tmp_path / "cli_star.sqlite"
    pq_dir = tmp_path / "cli_pq"
    xlsx_path = tmp_path / "cli_out.xlsx"
    memo_path = tmp_path / "cli_memo.md"

    args_run = parser.parse_args(
        [
            "run",
            "--suite-dir",
            str(FIXTURES_SUITE),
            "--db",
            str(db_path),
            "--parquet-dir",
            str(pq_dir),
            "--xlsx",
            str(xlsx_path),
            "--memo",
            str(memo_path),
            "--reset-db",
        ]
    )
    assert args_run.func(args_run) == 0

    args_close = parser.parse_args(
        [
            "close-month",
            "--period",
            "2026-03",
            "--db",
            str(db_path),
            "--parquet-dir",
            str(pq_dir),
            "--xlsx",
            str(xlsx_path),
        ]
    )
    assert args_close.func(args_close) == 0

    # Second close on same period returns exit code 1 cleanly
    assert args_close.func(args_close) == 1

    # Re-running pipeline WITHOUT --reset-db against closed 2026-03 must fail cleanly (FOP-CLOSE-409)
    args_rerun_closed = parser.parse_args(
        [
            "run",
            "--suite-dir",
            str(FIXTURES_SUITE),
            "--db",
            str(db_path),
            "--parquet-dir",
            str(pq_dir),
            "--xlsx",
            str(xlsx_path),
            "--memo",
            str(memo_path),
        ]
    )
    assert args_rerun_closed.func(args_rerun_closed) == 1

    args_self = parser.parse_args(["selftest", "--out", str(tmp_path / "st.json")])
    assert args_self.func(args_self) == 0

    args_cmp = parser.parse_args(["compare-naive", "--out", str(tmp_path / "cmp.json")])
    assert args_cmp.func(args_cmp) == 0


def test_markdown_gfm_anchors_no_unescaped_dollars_and_neutral_spanish() -> None:
    runbook_text = (ROOT_DIR / "RUNBOOK.md").read_text(encoding="utf-8")
    env_example_text = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")

    md_files = sorted([*ROOT_DIR.glob("*.md"), *(ROOT_DIR / "powerbi").glob("*.md")])
    assert {p.name for p in md_files} >= {
        "README.md",
        "RUNBOOK.md",
        "DECISIONS.md",
        "SEMANTIC_DICTIONARY.md",
    }

    # 1. No non-GFM {#...} anchors in any Markdown doc
    for md_file in md_files:
        text = md_file.read_text(encoding="utf-8")
        assert re.search(r"\{#[^}\s]+\}", text) is None, f"Non-GFM anchor in {md_file.name}"

    # 2. Neutral Spanish check (no vosotros / vuestro / standalone 'os')
    spain_plural_re = re.compile(r"\b(vosotros|vosotras|vuestro|vuestra|vuestros|vuestras|os)\b", re.IGNORECASE)
    for md_file in md_files:
        text = md_file.read_text(encoding="utf-8")
        # Exclude code fences (e.g. 'OS' in filenames/comments if any)
        lines_no_fence = []
        in_fence = False
        for ln in text.splitlines():
            if ln.strip().startswith("```") or ln.strip().startswith("~~~"):
                in_fence = not in_fence
                continue
            if not in_fence:
                lines_no_fence.append(re.sub(r"`[^`]*`", "", ln))
        hit = spain_plural_re.search("\n".join(lines_no_fence))
        assert hit is None, f"Non-neutral Spanish token {hit.group(0)!r} in {md_file.name}"

    assert "FOP_DOCS_BASE_URL" in env_example_text
    assert "FOP_DOCS_BASE_URL" in runbook_text

    # 3. Every <a id="..."></a> anchor in RUNBOOK.md must be unique and cover all err_* factories + AST literals
    anchors_list = re.findall(r'<a\s+id="([^"]+)"></a>', runbook_text)
    assert len(anchors_list) == len(set(anchors_list)), f"Duplicate anchors: {anchors_list}"
    anchors_set = set(anchors_list)

    catalog_errors = [
        FinOpsError("FOP-GENERIC", "generic"),
        err_bank_checksum_mismatch("s.n43", "bad"),
        err_bank_xml_security("s.xml"),
        err_schema_header_drift("s.csv", ["a"], ["b"]),
        err_post_close_mutation("2026-03", "e1"),
        err_sod_violation("c1", "ana"),
        err_case_conflict("c1", "stale"),
        err_invalid_api_key(),
        err_security_misconfigured(),
        err_invalid_payload("bad"),
        err_not_found("c1"),
    ]
    err_factories = {
        name for name, fn in inspect.getmembers(errors, inspect.isfunction) if name.startswith("err_")
    }
    assert len(catalog_errors) - 1 == len(err_factories), (
        f"Update catalog_errors to cover all err_* factories: {sorted(err_factories)}"
    )
    for err in catalog_errors:
        assert err.detail.docs_anchor in anchors_set, (
            f"Missing RUNBOOK.md anchor {err.detail.docs_anchor!r} for {err.detail.code}"
        )

    for py_file in (ROOT_DIR / "src").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.keyword)
                and node.arg == "docs_anchor"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                assert node.value.value in anchors_set, (
                    f"Missing RUNBOOK.md anchor {node.value.value!r} referenced in {py_file.name}"
                )

    # 4. Zero unescaped '$' outside inline/fenced code spans or inside Mermaid diagrams
    for md_file in md_files:
        doc_text = md_file.read_text(encoding="utf-8")
        fence_char: str | None = None
        in_mermaid = False
        for lineno, line in enumerate(doc_text.splitlines(), start=1):
            stripped = line.strip()
            if fence_char is None and (stripped.startswith("```") or stripped.startswith("~~~")):
                fence_char = stripped[:3]
                in_mermaid = stripped[3:].strip().lower().startswith("mermaid")
                continue
            if fence_char is not None and stripped.startswith(fence_char):
                fence_char = None
                in_mermaid = False
                continue
            if in_mermaid:
                assert "$" not in line, f"Unexpected '$' in Mermaid at {md_file.name}:{lineno}"
                continue
            if fence_char is not None:
                continue
            without_inline = re.sub(r"(`+)(?:(?!\1).)*?\1", "", line)
            assert "$" not in without_inline, (
                f"Unescaped '$' outside backticks at {md_file.name}:{lineno}: {line}"
            )
