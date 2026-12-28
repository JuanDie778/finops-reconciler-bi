"""Tests for Segregation of Duties (SoD) case workflow, optimistic locking, and FastAPI endpoints."""

from __future__ import annotations

import sqlite3
import threading
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from finops_reconciler_bi import errors
from finops_reconciler_bi.api.app import create_app
from finops_reconciler_bi.config import AppConfig
from finops_reconciler_bi.domain.models import LedgerEntry
from finops_reconciler_bi.domain.money import decimal_to_cents
from finops_reconciler_bi.errors import (
    FinOpsError,
    err_bank_checksum_mismatch,
    err_invalid_api_key,
    err_security_misconfigured,
)
from finops_reconciler_bi.warehouse.case_workflow import CaseWorkflowService
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse


def test_sod_workflow_optimistic_locking_and_audit_events() -> None:
    wh = StarWarehouse(":memory:")
    try:
        svc = CaseWorkflowService(wh)
        c = svc.create_case(
            case_id="case-100",
            source_ref_id="br-001",
            case_type="RECON:WRONG_PAYEE",
            severity="HIGH",
            amount=Decimal("890.00"),
            currency="EUR",
            vendor_key="LOGISTICA NORTE",
            summary="Beneficiario divergente",
        )
        assert c.status == "open" and c.version == 1

        # Analyst starts review (version 1 -> 2) and proposes resolution (version 2 -> 3)
        c = svc.transition_case(c.case_id, to_status="in_review", actor="ana", expected_version=1)
        assert c.version == 2
        c = svc.transition_case(
            c.case_id,
            to_status="pending_approval",
            actor="ana",
            expected_version=2,
            note="Verificado abono de devolucion",
        )
        assert c.version == 3 and c.proposer == "ana"

        # Same analyst tries to self-approve (even with different casing) -> FOP-SOD-403
        with pytest.raises(FinOpsError) as exc_sod:
            svc.transition_case(c.case_id, to_status="resolved", actor="ANA", expected_version=3)
        assert exc_sod.value.detail.code == "FOP-SOD-403"

        # Independent approver with stale version -> FOP-CASE-409
        with pytest.raises(FinOpsError) as exc_stale:
            svc.transition_case(c.case_id, to_status="resolved", actor="cfo", expected_version=2)
        assert exc_stale.value.detail.code == "FOP-CASE-409"

        # Independent approver with fresh version -> resolved (version 3 -> 4)
        c = svc.transition_case(
            c.case_id,
            to_status="resolved",
            actor="cfo",
            expected_version=3,
            note="Aprobado por CFO",
        )
        assert c.status == "resolved" and c.version == 4 and c.approver == "cfo"

        # Invalid transition from resolved -> pending_approval directly -> FOP-CASE-409
        with pytest.raises(FinOpsError) as exc_inv:
            svc.transition_case(c.case_id, to_status="pending_approval", actor="cfo", expected_version=4)
        assert exc_inv.value.detail.code == "FOP-CASE-409"

        # Reopen works and clears both proposer & approver for a clean new SoD cycle (version 4 -> 5)
        c = svc.transition_case(c.case_id, to_status="open", actor="auditor", expected_version=4)
        assert c.status == "open" and c.version == 5 and c.proposer is None and c.approver is None

        events = svc.list_events("case-100")
        assert len(events) == 5  # open(create) + in_review + pending_approval + resolved + open(reopen)
    finally:
        wh.close()


def test_multithreaded_optimistic_lock_race_allows_exactly_one_winner(tmp_path: Path) -> None:
    wh = StarWarehouse(tmp_path / "race.sqlite")
    try:
        svc = CaseWorkflowService(wh)
        svc.create_case(
            case_id="race-1",
            source_ref_id="br-race",
            case_type="RECON:WRONG_PAYEE",
            severity="HIGH",
            amount=Decimal("100.00"),
            currency="EUR",
            vendor_key="VENDOR",
            summary="Concurrent race test",
        )
        svc.transition_case("race-1", to_status="pending_approval", actor="ana", expected_version=1)
        results: list[str] = []
        results_lock = threading.Lock()

        def _worker(idx: int) -> None:
            try:
                svc.transition_case(
                    "race-1", to_status="resolved", actor=f"cfo_{idx}", expected_version=2
                )
                outcome = "OK"
            except FinOpsError as exc:
                outcome = exc.detail.code
            with results_lock:
                results.append(outcome)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert results.count("OK") == 1
        assert results.count("FOP-CASE-409") == 7
    finally:
        wh.close()


def test_fastapi_fail_closed_auth_sod_close_and_docs_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Fail-closed in prod without FOP_API_KEY -> HTTP 503 FOP-CFG-503
    wh_prod = StarWarehouse(":memory:")
    prod_client = TestClient(create_app(config=AppConfig(env="prod", api_key=""), warehouse=wh_prod))
    r_503 = prod_client.get("/v1/kpis")
    assert r_503.status_code == 503
    assert r_503.json()["error"]["code"] == "FOP-CFG-503"
    wh_prod.close()

    # 2. Full authenticated API lifecycle with custom docs_base_url
    wh = StarWarehouse(":memory:")
    wh.upsert_ledger_entries(
        [
            LedgerEntry(
                entry_id="API-L1",
                doc_type="INVOICE",
                account_id="ES-A",
                booking_date=date(2026, 3, 12),
                amount=Decimal("-500.00"),
                amount_cents=decimal_to_cents("-500.00"),
                currency="EUR",
                vendor_raw="Proveedor API",
                vendor_key="PROVEEDOR API",
                vendor_group="PROVEEDOR API",
                department_id="OPS",
                department_name="Operaciones",
            )
        ]
    )
    CaseWorkflowService(wh).create_case(
        case_id="case-api-1",
        source_ref_id="br-1",
        case_type="RECON:AMOUNT_MISMATCH",
        severity="HIGH",
        amount=Decimal("500.00"),
        currency="EUR",
        vendor_key="PROVEEDOR API",
        summary="Descuadre API",
    )

    cfg = AppConfig(
        env="test",
        api_key="secret-k",
        docs_base_url="https://intranet.cliente.es/RUNBOOK.md#",
    )
    client = TestClient(create_app(config=cfg, warehouse=wh))
    hdrs = {"X-API-Key": "secret-k"}

    assert client.get("/health").status_code == 200
    assert client.get("/v1/kpis").status_code == 401
    assert client.get("/v1/kpis", headers={"X-API-Key": "wrong"}).json()["error"]["code"] == "FOP-AUTH-001"

    # NO_DATA on empty period
    r_nd = client.get("/v1/kpis?period=2025-01", headers=hdrs)
    assert r_nd.status_code == 200
    assert r_nd.json()["kpis"]["status"] == "NO_DATA"

    # Validation error -> stable FOP-PAYLOAD-001 with custom docs_base_url
    r_422 = client.post(
        "/v1/cases/case-api-1/transition",
        json={"to_status": "bogus_status", "actor": "ana", "expected_version": 1},
        headers=hdrs,
    )
    assert r_422.status_code == 422
    assert r_422.json()["error"]["code"] == "FOP-PAYLOAD-001"
    assert r_422.json()["error"]["docs_url"] == "https://intranet.cliente.es/RUNBOOK.md#fop-payload-001"

    # SoD flow via API
    r_prop = client.post(
        "/v1/cases/case-api-1/transition",
        json={"to_status": "pending_approval", "actor": "analista", "expected_version": 1},
        headers=hdrs,
    )
    assert r_prop.status_code == 200
    assert r_prop.json()["case"]["version"] == 2

    r_self = client.post(
        "/v1/cases/case-api-1/transition",
        json={"to_status": "resolved", "actor": "analista", "expected_version": 2},
        headers=hdrs,
    )
    assert r_self.status_code == 403
    assert r_self.json()["error"]["code"] == "FOP-SOD-403"

    r_ok = client.post(
        "/v1/cases/case-api-1/transition",
        json={"to_status": "resolved", "actor": "cfo", "expected_version": 2, "note": "OK"},
        headers=hdrs,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["case"]["status"] == "resolved"

    # Close period 2026-03 -> subsequent backdated entry returns HTTP 409 FOP-CLOSE-409
    r_close = client.post("/v1/close", json={"period_ym": "2026-03", "closed_by": "cfo"}, headers=hdrs)
    assert r_close.status_code == 200
    assert len(r_close.json()["period_close"]["fingerprint_sha256"]) == 64

    r_mut = client.post(
        "/v1/ledger/entries",
        json={
            "entry_id": "LATE-BACKDATE",
            "account_id": "ES-A",
            "booking_date": "2026-03-29",
            "amount": "-999.00",
            "vendor_name": "Backdate SL",
        },
        headers=hdrs,
    )
    assert r_mut.status_code == 409
    assert r_mut.json()["error"]["code"] == "FOP-CLOSE-409"
    assert r_mut.json()["error"]["docs_url"] == "https://intranet.cliente.es/RUNBOOK.md#fop-close-409"

    # 404 case
    r_404 = client.post(
        "/v1/cases/no-existe/transition",
        json={"to_status": "in_review", "actor": "ana", "expected_version": 1},
        headers=hdrs,
    )
    assert r_404.status_code == 404
    assert r_404.json()["error"]["code"] == "FOP-NOTFOUND-404"

    # Strict API payload validation: invalid doc_type and invalid month ('2026-99') -> 422 FOP-PAYLOAD-001
    r_bad_doc = client.post(
        "/v1/ledger/entries",
        json={
            "entry_id": "BAD-DOC",
            "account_id": "ES-A",
            "booking_date": "2026-04-05",
            "amount": "-10.00",
            "vendor_name": "Test SL",
            "doc_type": "GARBAGE_TYPE",
        },
        headers=hdrs,
    )
    assert r_bad_doc.status_code == 422
    assert r_bad_doc.json()["error"]["code"] == "FOP-PAYLOAD-001"

    r_bad_ym = client.post("/v1/close", json={"period_ym": "2026-99", "closed_by": "cfo"}, headers=hdrs)
    assert r_bad_ym.status_code == 422
    assert r_bad_ym.json()["error"]["code"] == "FOP-PAYLOAD-001"
    wh.close()

    # Env var normalization for FOP_DOCS_BASE_URL
    monkeypatch.setenv("FOP_DOCS_BASE_URL", "https://docs.empresa.es/RUNBOOK.md#old")
    assert err_invalid_api_key().to_envelope()["error"]["docs_url"] == "https://docs.empresa.es/RUNBOOK.md#fop-auth-001"
    monkeypatch.setenv("FOP_DOCS_BASE_URL", "   #  ")
    assert err_bank_checksum_mismatch("x.n43", "bad").to_envelope()["error"]["docs_url"] == "RUNBOOK.md#fop-bank-001"
    monkeypatch.setattr(errors, "DOCS_ANCHOR_BASE", "https://override.local/RUNBOOK.md # ")
    assert err_security_misconfigured().to_envelope()["error"]["docs_url"] == "https://override.local/RUNBOOK.md#fop-cfg-503"


def test_fastapi_lifespan_closes_owned_warehouse_and_validates_vendor_and_currency(
    tmp_path: Path,
) -> None:
    # 1. When warehouse is None, FastAPI lifespan must close its owned SQLite warehouse on shutdown
    owned_db = tmp_path / "owned_api.sqlite"
    cfg = AppConfig(env="test", api_key="secret-k", db_path=owned_db)
    app = create_app(config=cfg)
    hdrs = {"X-API-Key": "secret-k"}

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

        # Whitespace-only vendor_name -> 422 FOP-PAYLOAD-001
        for blank_vendor in ("   ", "\t\n "):
            r_blank = client.post(
                "/v1/ledger/entries",
                json={
                    "entry_id": "E-BLANK",
                    "account_id": "ES-A",
                    "booking_date": "2026-04-05",
                    "amount": "-10.00",
                    "currency": "EUR",
                    "vendor_name": blank_vendor,
                },
                headers=hdrs,
            )
            assert r_blank.status_code == 422
            assert r_blank.json()["error"]["code"] == "FOP-PAYLOAD-001"

        # Invalid ISO currency codes (including trailing newline and non-ASCII) -> 422 FOP-PAYLOAD-001
        for bad_ccy in ("", "EU", "EURO", "123", "EU1", "E$R", " EUR ", "EUR\n", "ÄUR"):
            r_ccy = client.post(
                "/v1/ledger/entries",
                json={
                    "entry_id": "E-CCY",
                    "account_id": "ES-A",
                    "booking_date": "2026-04-05",
                    "amount": "-10.00",
                    "currency": bad_ccy,
                    "vendor_name": "Proveedor Valido S.L.",
                },
                headers=hdrs,
            )
            assert r_ccy.status_code == 422, f"Expected 422 for currency={bad_ccy!r}"
            assert r_ccy.json()["error"]["code"] == "FOP-PAYLOAD-001"

        # Whitespace-only department_id/department_name, closed_by, and transition actor -> 422 FOP-PAYLOAD-001
        r_dept = client.post(
            "/v1/ledger/entries",
            json={
                "entry_id": "E-DEPT",
                "account_id": "ES-A",
                "booking_date": "2026-04-05",
                "amount": "-10.00",
                "currency": "EUR",
                "vendor_name": "Proveedor Valido S.L.",
                "department_id": "   ",
            },
            headers=hdrs,
        )
        assert r_dept.status_code == 422
        assert r_dept.json()["error"]["code"] == "FOP-PAYLOAD-001"

        r_close_blank = client.post(
            "/v1/close",
            json={"period_ym": "2026-04", "closed_by": "   "},
            headers=hdrs,
        )
        assert r_close_blank.status_code == 422
        assert r_close_blank.json()["error"]["code"] == "FOP-PAYLOAD-001"

        r_actor_blank = client.post(
            "/v1/cases/any-case/transition",
            json={"to_status": "in_review", "actor": "   ", "expected_version": 1},
            headers=hdrs,
        )
        assert r_actor_blank.status_code == 422
        assert r_actor_blank.json()["error"]["code"] == "FOP-PAYLOAD-001"

        # Valid 3-letter lowercase currency & trimmed vendor_name succeed cleanly
        r_ok = client.post(
            "/v1/ledger/entries",
            json={
                "entry_id": "E-VALID-USD",
                "account_id": "ES-A",
                "booking_date": "2026-04-05",
                "amount": "-25.50",
                "currency": "usd",
                "vendor_name": "  Proveedor Valido S.L.  ",
            },
            headers=hdrs,
        )
        assert r_ok.status_code == 200
        stored = app.state.warehouse.conn.execute(
            "SELECT currency FROM fact_ledger_entries WHERE entry_id = 'E-VALID-USD'"
        ).fetchone()
        assert stored is not None and stored["currency"] == "USD"

        # Direct StarWarehouse.close_period also rejects whitespace-only closed_by
        with pytest.raises(FinOpsError) as exc_cb:
            app.state.warehouse.close_period("2026-04", closed_by="   ")
        assert exc_cb.value.detail.code == "FOP-PAYLOAD-001"

    # After context exit (lifespan shutdown), owned SQLite connection MUST be closed
    with pytest.raises(sqlite3.ProgrammingError):
        app.state.warehouse.conn.execute("SELECT 1")

    # 2. When caller injects an external warehouse, lifespan shutdown MUST NOT close it
    external_wh = StarWarehouse(":memory:")
    try:
        ext_app = create_app(config=AppConfig(env="test", api_key=""), warehouse=external_wh)
        with TestClient(ext_app) as ext_client:
            assert ext_client.get("/health").status_code == 200
        assert external_wh.conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        external_wh.close()
