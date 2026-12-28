"""FastAPI service: /health, /v1/kpis, /v1/budget-vs-actual, /v1/cases, /v1/cases/{id}/transition, /v1/close."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from finops_reconciler_bi import __version__
from finops_reconciler_bi.config import AppConfig
from finops_reconciler_bi.domain.models import CaseStatus, LedgerEntry
from finops_reconciler_bi.domain.money import decimal_to_cents, quantize_cents
from finops_reconciler_bi.domain.vendor_norm import resolve_vendor_group
from finops_reconciler_bi.errors import (
    FinOpsError,
    err_invalid_api_key,
    err_invalid_payload,
    err_security_misconfigured,
)
from finops_reconciler_bi.warehouse.case_workflow import CaseWorkflowService
from finops_reconciler_bi.warehouse.semantic_layer import (
    get_budget_vs_actual,
    get_cash_bridge,
    get_executive_kpis,
)
from finops_reconciler_bi.warehouse.star_builder import StarWarehouse


def _require_non_blank_text(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("El campo no puede estar vacio ni contener solo espacios.")
    return cleaned


class CaseTransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_status: CaseStatus
    actor: str = Field(min_length=1)
    expected_version: int = Field(ge=1)
    note: str = ""

    @field_validator("actor")
    @classmethod
    def _reject_blank_actor(cls, value: str) -> str:
        return _require_non_blank_text(value)


class PeriodCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_ym: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    closed_by: str = Field(default="controller", min_length=1)

    @field_validator("closed_by")
    @classmethod
    def _reject_blank_closed_by(cls, value: str) -> str:
        return _require_non_blank_text(value)


class LedgerEntryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    booking_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    amount: str = Field(min_length=1)
    currency: str = Field(default="EUR", pattern=r"^[A-Za-z]{3}$")
    vendor_name: str = Field(min_length=1)
    department_id: str = "OPS"
    department_name: str = "Operaciones"
    doc_type: Literal["INVOICE", "CREDIT_NOTE", "PAYMENT", "EXPENSE", "REVENUE"] = "INVOICE"

    @field_validator("entry_id", "account_id", "vendor_name", "department_id", "department_name")
    @classmethod
    def _reject_blank_text(cls, value: str) -> str:
        return _require_non_blank_text(value)


def create_app(
    *,
    config: AppConfig | None = None,
    warehouse: StarWarehouse | None = None,
) -> FastAPI:
    cfg = config or AppConfig()
    owns_warehouse = warehouse is None
    wh = warehouse if warehouse is not None else StarWarehouse(cfg.db_path)
    cases_svc = CaseWorkflowService(wh)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_warehouse:
                wh.close()

    app = FastAPI(
        title="finops-reconciler-bi API",
        version=__version__,
        description="Capa semantica gobernada, workflow de excepciones con SoD y cierre mensual auditable.",
        lifespan=_lifespan,
    )
    app.state.config = cfg
    app.state.warehouse = wh
    app.state.cases_svc = cases_svc

    @app.exception_handler(FinOpsError)
    async def _finops_error_handler(_request: Request, exc: FinOpsError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.detail.http_status,
            content=exc.to_envelope(docs_base_url=cfg.docs_base_url),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        err = err_invalid_payload(
            f"Error de validacion en payload: {exc.errors()[0].get('msg', 'campo invalido')}",
            http_status=422,
        )
        return JSONResponse(
            status_code=422,
            content=err.to_envelope(docs_base_url=cfg.docs_base_url),
        )

    def _require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
        if cfg.is_prod and not cfg.api_key:
            raise err_security_misconfigured()
        if not cfg.api_key:
            return
        if not x_api_key or not hmac.compare_digest(x_api_key, cfg.api_key):
            raise err_invalid_api_key()

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "finops-reconciler-bi",
            "version": __version__,
            "env": cfg.env,
            "local_timezone": cfg.local_timezone,
        }

    @app.get("/v1/kpis", dependencies=[Depends(_require_api_key)])
    def read_kpis(
        period: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    ) -> dict[str, Any]:
        kpis = get_executive_kpis(wh, period_ym=period)
        bridge = get_cash_bridge(wh)
        return {"kpis": kpis, "cash_bridge": bridge}

    @app.get("/v1/budget-vs-actual", dependencies=[Depends(_require_api_key)])
    def read_budget_vs_actual(
        period: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    ) -> dict[str, Any]:
        return get_budget_vs_actual(wh, year_month=period)

    @app.get("/v1/cases", dependencies=[Depends(_require_api_key)])
    def list_cases(status: str | None = Query(default=None)) -> dict[str, Any]:
        items = cases_svc.list_cases(status=status)
        return {
            "count": len(items),
            "items": [c.model_dump(mode="json") for c in items],
        }

    @app.post("/v1/cases/{case_id}/transition", dependencies=[Depends(_require_api_key)])
    def transition_case(case_id: str, payload: CaseTransitionRequest) -> dict[str, Any]:
        updated = cases_svc.transition_case(
            case_id,
            to_status=payload.to_status,
            actor=payload.actor,
            expected_version=payload.expected_version,
            note=payload.note,
        )
        return {
            "case": updated.model_dump(mode="json"),
            "events_count": len(cases_svc.list_events(case_id)),
        }

    @app.post("/v1/close", dependencies=[Depends(_require_api_key)])
    def close_month(payload: PeriodCloseRequest) -> dict[str, Any]:
        rec = wh.close_period(payload.period_ym, closed_by=payload.closed_by)
        return {"period_close": rec.to_dict()}

    @app.post("/v1/ledger/entries", dependencies=[Depends(_require_api_key)])
    def add_ledger_entry(payload: LedgerEntryCreateRequest) -> dict[str, Any]:
        try:
            b_date = date.fromisoformat(payload.booking_date)
            amt = quantize_cents(payload.amount)
        except (ValueError, TypeError) as exc:
            raise err_invalid_payload(f"Importe o fecha invalida: {exc}", http_status=422) from exc
        v_key, v_grp, _ = resolve_vendor_group(payload.vendor_name)
        entry = LedgerEntry(
            entry_id=payload.entry_id,
            doc_type=payload.doc_type,
            account_id=payload.account_id,
            booking_date=b_date,
            amount=amt,
            amount_cents=decimal_to_cents(amt),
            currency=payload.currency.upper(),
            vendor_raw=payload.vendor_name,
            vendor_key=v_key,
            vendor_group=v_grp,
            department_id=payload.department_id,
            department_name=payload.department_name,
        )
        wh.upsert_ledger_entries([entry], enforce_close_lock=True)
        return {"inserted": True, "entry_id": entry.entry_id, "period_ym": entry.period_ym}

    return app
