"""Optional strictly read-only MCP server over the governed FinOps semantic layer (Phase 6).

Exposes 3 read-only inspection tools compatible with both mcp 1.x (FastMCP) and mcp 2.x (MCPServer):
1. query_governed_kpis: read executive KPIs, anti-fan-out budget vs actual, and cash bridge.
2. list_unreconciled_breaks: inspect open reconciliation breaks and SoD exception cases.
3. get_public_spend_findings: read aggregated and top SA1-SA6 / C1-C8 findings.

BY DESIGN: Zero write tools exist. An AI agent connected via MCP cannot mutate the ledger,
approve SoD cases, or close/reopen accounting periods.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

try:
    # mcp >= 2.0 renamed FastMCP -> MCPServer
    from mcp.server.mcpserver import MCPServer as _MCPServerClass
except ImportError:
    # mcp 1.x compatibility
    from mcp.server.fastmcp import FastMCP as _MCPServerClass  # type: ignore[no-redef]

from finops_reconciler_bi.domain.money import cents_to_decimal
from finops_reconciler_bi.warehouse.case_workflow import CaseWorkflowService
from finops_reconciler_bi.warehouse.semantic_layer import (
    get_budget_vs_actual,
    get_cash_bridge,
    get_executive_kpis,
    list_unreconciled_bridges,
)
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse

mcp = _MCPServerClass("finops-reconciler-bi-readonly")


def list_registered_tool_names() -> set[str]:
    """Return registered MCP tool names across both mcp 1.x (FastMCP) and mcp 2.x (MCPServer)."""
    tools = asyncio.run(mcp.list_tools())
    return {t.name for t in tools}


@mcp.tool()
def query_governed_kpis(
    db_path: str = "outputs/finops_star.sqlite",
    period_ym: str | None = None,
) -> dict[str, Any]:
    """Query governed FinOps executive KPIs, anti-fan-out Budget vs Actual, and Cash Bridge (read-only)."""
    path = Path(db_path)
    if not path.exists():
        return {"read_only": True, "status": "NO_DATA", "note": f"Warehouse SQLite no encontrado en {db_path}"}

    wh = StarWarehouse(path, read_only=True)
    try:
        return {
            "read_only": True,
            "kpis": get_executive_kpis(wh, period_ym=period_ym),
            "budget_vs_actual": get_budget_vs_actual(wh, year_month=period_ym),
            "cash_bridge": get_cash_bridge(wh),
        }
    finally:
        wh.close()


@mcp.tool()
def list_unreconciled_breaks(
    db_path: str = "outputs/finops_star.sqlite",
) -> dict[str, Any]:
    """List open reconciliation breaks and pending SoD exception cases (strictly read-only)."""
    path = Path(db_path)
    if not path.exists():
        return {"read_only": True, "breaks_count": 0, "breaks": [], "open_cases": []}

    wh = StarWarehouse(path, read_only=True)
    try:
        breaks = list_unreconciled_bridges(wh)
        open_cases = [
            c.model_dump(mode="json")
            for c in CaseWorkflowService(wh).list_cases()
            if c.status in ("open", "in_review", "pending_approval")
        ]
        return {
            "read_only": True,
            "breaks_count": len(breaks),
            "breaks": breaks,
            "open_cases_count": len(open_cases),
            "open_cases": open_cases,
        }
    finally:
        wh.close()


@mcp.tool()
def get_public_spend_findings(
    db_path: str = "outputs/finops_star.sqlite",
    rule_id: str | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Query vectorized SA1-SA6 / C1-C8 spend audit findings and recovery breakdown (read-only)."""
    path = Path(db_path)
    if not path.exists():
        return {"read_only": True, "summary_by_rule": [], "findings": []}

    safe_limit = max(1, min(int(limit), 200))
    wh = StarWarehouse(path, read_only=True)
    try:
        with wh.lock:
            summary_rows = wh.conn.execute("SELECT * FROM v_spend_audit_summary").fetchall()
            if rule_id:
                finding_rows = wh.conn.execute(
                    """
                    SELECT * FROM fact_spend_audit_findings
                    WHERE rule_id = ?
                    ORDER BY ABS(potential_recovery_cents) DESC, ABS(amount_cents) DESC, finding_id
                    LIMIT ?
                    """,
                    (rule_id.strip().upper(), safe_limit),
                ).fetchall()
            else:
                finding_rows = wh.conn.execute(
                    """
                    SELECT * FROM fact_spend_audit_findings
                    ORDER BY ABS(potential_recovery_cents) DESC, ABS(amount_cents) DESC, finding_id
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()

        summary = [
            {
                "category": r["category"],
                "rule_id": r["rule_id"],
                "currency": r["currency"],
                "finding_count": int(r["finding_count"]),
                "total_flagged": str(cents_to_decimal(int(r["total_flagged_cents"]))),
                "potential_recovery": str(cents_to_decimal(int(r["potential_recovery_cents"]))),
            }
            for r in summary_rows
        ]
        findings = [
            {
                "finding_id": r["finding_id"],
                "rule_id": r["rule_id"],
                "severity": r["severity"],
                "category": r["category"],
                "entity_id": r["entity_id"],
                "vendor_key": r["vendor_key"],
                "department_name": r["department_name"],
                "amount": str(cents_to_decimal(int(r["amount_cents"]))),
                "potential_recovery": str(cents_to_decimal(int(r["potential_recovery_cents"]))),
                "currency": r["currency"],
                "is_sentinel": bool(r["is_sentinel"]),
                "detail": r["detail"],
            }
            for r in finding_rows
        ]
        return {
            "read_only": True,
            "summary_by_rule": summary,
            "findings_returned": len(findings),
            "findings": findings,
        }
    finally:
        wh.close()


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
