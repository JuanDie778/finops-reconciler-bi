"""Audited Exception Case Workflow with Segregation of Duties (SoD) and Optimistic Locking."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from finops_reconciler_bi.domain.models import (
    CaseStatus,
    ControlFinding,
    ExceptionCase,
    ReconBridge,
)
from finops_reconciler_bi.domain.money import cents_to_decimal, decimal_to_cents
from finops_reconciler_bi.errors import err_case_conflict, err_not_found, err_sod_violation
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse

ALLOWED_TRANSITIONS: dict[CaseStatus, set[CaseStatus]] = {
    "open": {"in_review", "pending_approval"},
    "in_review": {"pending_approval"},
    "pending_approval": {"resolved", "dismissed", "in_review"},
    "resolved": {"open"},
    "dismissed": {"open"},
}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _row_to_case(row: Any) -> ExceptionCase:
    return ExceptionCase(
        case_id=row["case_id"],
        source_ref_id=row["source_ref_id"],
        case_type=row["case_type"],
        status=row["status"],
        version=int(row["version"]),
        severity=row["severity"],
        amount=cents_to_decimal(int(row["amount_cents"])),
        currency=row["currency"],
        vendor_key=row["vendor_key"],
        summary=row["summary"],
        proposer=row["proposer"],
        approver=row["approver"],
        resolution_note=row["resolution_note"] or "",
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class CaseWorkflowService:
    """Manages exception cases with strict SoD (proposer != approver) and version-checked updates."""

    def __init__(self, warehouse: StarWarehouse) -> None:
        self.warehouse = warehouse

    def create_case(
        self,
        *,
        case_id: str,
        source_ref_id: str,
        case_type: str,
        severity: str,
        amount: Decimal,
        currency: str,
        vendor_key: str,
        summary: str,
        actor: str = "system",
    ) -> ExceptionCase:
        now = _utc_now()
        with self.warehouse.lock:
            existing = self.warehouse.conn.execute(
                "SELECT * FROM exception_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            if existing is not None:
                return _row_to_case(existing)
            self.warehouse.conn.execute(
                """
                INSERT INTO exception_cases (
                    case_id, source_ref_id, case_type, status, version, severity,
                    amount_cents, currency, vendor_key, summary, proposer, approver,
                    resolution_note, created_at, updated_at
                )
                VALUES (?, ?, ?, 'open', 1, ?, ?, ?, ?, ?, NULL, NULL, '', ?, ?)
                """,
                (
                    case_id,
                    source_ref_id,
                    case_type,
                    severity,
                    decimal_to_cents(amount),
                    currency,
                    vendor_key or "UNKNOWN",
                    summary,
                    now,
                    now,
                ),
            )
            self.warehouse.conn.execute(
                """
                INSERT INTO case_events (case_id, from_status, to_status, actor, version_after, note, created_at)
                VALUES (?, NULL, 'open', ?, 1, ?, ?)
                """,
                (case_id, actor, f"Caso abierto automaticamente: {case_type}", now),
            )
            self.warehouse.conn.commit()
            row = self.warehouse.conn.execute(
                "SELECT * FROM exception_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            return _row_to_case(row)

    def seed_from_breaks_and_findings(
        self,
        bridges: list[ReconBridge],
        findings: list[ControlFinding],
    ) -> list[ExceptionCase]:
        clean_statuses = {
            "MATCHED",
            "MATCHED_ALIAS",
            "MATCHED_BATCH_1_TO_N",
            "MATCHED_INSTALLMENTS_N_TO_1",
            "RECON_OPT_OUT_CASH",
            "INTERNAL_TRANSFER",
        }
        created: list[ExceptionCase] = []
        for br in bridges:
            if br.status in clean_statuses:
                continue
            sev = (
                "HIGH"
                if br.status in ("DUPLICATE", "WRONG_PAYEE", "CURRENCY_MISMATCH", "AMOUNT_MISMATCH")
                else "MEDIUM"
            )
            created.append(
                self.create_case(
                    case_id=f"case-{br.bridge_id}",
                    source_ref_id=br.bridge_id,
                    case_type=f"RECON:{br.status}",
                    severity=sev,
                    amount=abs(br.delta_amount) if br.delta_amount != Decimal("0.00") else abs(br.ledger_amount or br.bank_amount),
                    currency=br.currency,
                    vendor_key="RECON_BREAK",
                    summary=br.notes,
                )
            )
        for f in findings:
            if f.category != "LEDGER_CONTROL":
                continue
            created.append(
                self.create_case(
                    case_id=f"case-{f.finding_id}",
                    source_ref_id=f.finding_id,
                    case_type=f"CONTROL:{f.rule_id}",
                    severity=f.severity,
                    amount=abs(f.amount),
                    currency=f.currency,
                    vendor_key=f.vendor_key,
                    summary=f.detail,
                )
            )
        return created

    def get_case(self, case_id: str) -> ExceptionCase:
        with self.warehouse.lock:
            row = self.warehouse.conn.execute(
                "SELECT * FROM exception_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            if row is None:
                raise err_not_found(f"case:{case_id}")
            return _row_to_case(row)

    def list_cases(self, *, status: str | None = None) -> list[ExceptionCase]:
        with self.warehouse.lock:
            if status:
                rows = self.warehouse.conn.execute(
                    "SELECT * FROM exception_cases WHERE status = ? ORDER BY case_id",
                    (status,),
                ).fetchall()
            else:
                rows = self.warehouse.conn.execute(
                    "SELECT * FROM exception_cases ORDER BY case_id"
                ).fetchall()
            return [_row_to_case(r) for r in rows]

    def list_events(self, case_id: str) -> list[dict[str, Any]]:
        with self.warehouse.lock:
            rows = self.warehouse.conn.execute(
                "SELECT * FROM case_events WHERE case_id = ? ORDER BY event_id",
                (case_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def transition_case(
        self,
        case_id: str,
        *,
        to_status: CaseStatus,
        actor: str,
        expected_version: int,
        note: str = "",
        enforce_sod: bool = True,
    ) -> ExceptionCase:
        """Apply audited state transition with optimistic locking and SoD (proposer != approver)."""
        clean_actor = actor.strip()
        if not clean_actor:
            raise err_case_conflict(case_id, "El campo 'actor' es obligatorio para auditar la transicion.")

        with self.warehouse.lock:
            row = self.warehouse.conn.execute(
                "SELECT * FROM exception_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            if row is None:
                raise err_not_found(f"case:{case_id}")

            current_status: CaseStatus = row["status"]
            current_version = int(row["version"])
            proposer: str | None = row["proposer"]
            approver: str | None = row["approver"]

            if expected_version != current_version:
                raise err_case_conflict(
                    case_id,
                    f"Version obsoleta: enviada={expected_version}, vigente={current_version}.",
                )

            if to_status not in ALLOWED_TRANSITIONS.get(current_status, set()):
                raise err_case_conflict(
                    case_id,
                    f"Transicion invalida: {current_status} -> {to_status}.",
                )

            new_proposer = proposer
            new_approver = approver

            if to_status == "pending_approval":
                new_proposer = clean_actor
                new_approver = None
            elif to_status in ("resolved", "dismissed"):
                if enforce_sod:
                    if not proposer:
                        raise err_case_conflict(
                            case_id,
                            "No se puede aprobar un caso sin propuesta previa registrada (proposer).",
                        )
                    if proposer.strip().lower() == clean_actor.lower():
                        raise err_sod_violation(case_id, clean_actor)
                new_approver = clean_actor
            elif to_status == "open":
                # Reopen clears previous proposal and approval so a fresh SoD cycle is enforced
                new_proposer = None
                new_approver = None

            next_version = current_version + 1
            now = _utc_now()
            cur = self.warehouse.conn.execute(
                """
                UPDATE exception_cases
                SET status = ?, version = ?, proposer = ?, approver = ?,
                    resolution_note = ?, updated_at = ?
                WHERE case_id = ? AND version = ?
                """,
                (
                    to_status,
                    next_version,
                    new_proposer,
                    new_approver,
                    note or row["resolution_note"],
                    now,
                    case_id,
                    expected_version,
                ),
            )
            if cur.rowcount != 1:
                raise err_case_conflict(case_id, "Conflicto concurrente al actualizar version.")

            self.warehouse.conn.execute(
                """
                INSERT INTO case_events (case_id, from_status, to_status, actor, version_after, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (case_id, current_status, to_status, clean_actor, next_version, note, now),
            )
            self.warehouse.conn.commit()
            updated = self.warehouse.conn.execute(
                "SELECT * FROM exception_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            return _row_to_case(updated)
