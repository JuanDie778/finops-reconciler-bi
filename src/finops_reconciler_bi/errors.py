"""Stable error envelope contract ({code, message, type, request_id, hint, docs_url})."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import Any

DEFAULT_DOCS_ANCHOR_BASE = "RUNBOOK.md"
DEFAULT_DOCS_ANCHOR = "codigos-de-error"


class _EnvDefaultStr(str):
    """Sentinel str subclass marking DOCS_ANCHOR_BASE as unmodified from import-time env."""


def normalize_docs_base_url(raw: str | None) -> str:
    """Normalize a docs base URL/path by removing whitespace and any '#...' fragment."""
    if not raw:
        return DEFAULT_DOCS_ANCHOR_BASE
    cleaned = raw.split("#", 1)[0].strip()
    return cleaned or DEFAULT_DOCS_ANCHOR_BASE


def normalize_docs_anchor(raw: str | None) -> str:
    """Normalize a fragment anchor, stripping leading '#' and falling back cleanly."""
    if not raw:
        return DEFAULT_DOCS_ANCHOR
    cleaned = raw.lstrip(" \t\r\n#").split("#", 1)[0].strip()
    return cleaned or DEFAULT_DOCS_ANCHOR


DOCS_ANCHOR_BASE: str = _EnvDefaultStr(normalize_docs_base_url(os.getenv("FOP_DOCS_BASE_URL")))


def get_docs_base_url(base_url: str | None = None) -> str:
    """Resolve documentation base URL from explicit override, DOCS_ANCHOR_BASE, FOP_DOCS_BASE_URL, or RUNBOOK.md."""
    if base_url is not None:
        return normalize_docs_base_url(base_url)
    if not isinstance(DOCS_ANCHOR_BASE, _EnvDefaultStr):
        return normalize_docs_base_url(DOCS_ANCHOR_BASE)
    env_raw = os.getenv("FOP_DOCS_BASE_URL")
    if env_raw is not None:
        return normalize_docs_base_url(env_raw)
    return DEFAULT_DOCS_ANCHOR_BASE


@dataclass(frozen=True)
class ErrorDetail:
    code: str
    message: str
    error_type: str
    hint: str
    http_status: int = 400
    docs_anchor: str = DEFAULT_DOCS_ANCHOR
    request_id: str | None = None

    def to_envelope(
        self,
        request_id: str | None = None,
        docs_base_url: str | None = None,
    ) -> dict[str, Any]:
        rid = request_id or self.request_id or f"req_{uuid.uuid4().hex[:12]}"
        base = get_docs_base_url(docs_base_url)
        anchor = normalize_docs_anchor(self.docs_anchor)
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "type": self.error_type,
                "request_id": rid,
                "hint": self.hint,
                "docs_url": f"{base}#{anchor}",
            }
        }


class FinOpsError(Exception):
    """Domain/API exception that always renders a stable operator-friendly envelope."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        error_type: str = "validation_error",
        hint: str = "Revise la entrada y consulte RUNBOOK.md.",
        http_status: int = 400,
        docs_anchor: str = DEFAULT_DOCS_ANCHOR,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.detail = ErrorDetail(
            code=code,
            message=message,
            error_type=error_type,
            hint=hint,
            http_status=http_status,
            docs_anchor=docs_anchor,
            request_id=request_id,
        )

    def to_envelope(
        self,
        request_id: str | None = None,
        docs_base_url: str | None = None,
    ) -> dict[str, Any]:
        return self.detail.to_envelope(request_id=request_id, docs_base_url=docs_base_url)


# Stable error catalog (every anchor verified against RUNBOOK.md)
def err_bank_checksum_mismatch(source: str, detail: str) -> FinOpsError:
    return FinOpsError(
        code="FOP-BANK-001",
        message=f"Extracto bancario rechazado ({source}): {detail}",
        error_type="bank_statement_integrity_error",
        hint="Solicite al banco la re-descarga completa del fichero Norma 43 o CAMT.053 y verifique el saldo final.",
        http_status=422,
        docs_anchor="fop-bank-001",
    )


def err_bank_xml_security(source: str, detail: str = "Declaracion DOCTYPE/ENTITY prohibida") -> FinOpsError:
    return FinOpsError(
        code="FOP-BANK-002",
        message=f"XML CAMT.053 bloqueado por politica anti-XXE ({source}): {detail}.",
        error_type="xml_security_error",
        hint="Rechace ficheros XML con DOCTYPE/ENTITY externos y obtenga el extracto ISO 20022 directo de banca online.",
        http_status=422,
        docs_anchor="fop-bank-002",
    )


def err_schema_header_drift(source: str, missing_columns: list[str], actual_columns: list[str]) -> FinOpsError:
    return FinOpsError(
        code="FOP-SCHEMA-001",
        message=(
            f"Deriva de esquema detectada en {source}: faltan columnas obligatorias "
            f"{missing_columns} (recibidas: {actual_columns})."
        ),
        error_type="schema_contract_violation",
        hint="Actualice el mapeo explicito de columnas del cliente o restaure las cabeceras del contrato antes de cargar.",
        http_status=422,
        docs_anchor="fop-schema-001",
    )


def err_post_close_mutation(period: str, entity_ref: str) -> FinOpsError:
    return FinOpsError(
        code="FOP-CLOSE-409",
        message=(
            f"POST_CLOSE_MUTATION: el periodo contable {period} ya esta cerrado; "
            f"bloqueada la escritura de {entity_ref}."
        ),
        error_type="period_closed_conflict",
        hint="Registre un asiento de ajuste en el periodo abierto actual o ejecute un procedimiento formal de reapertura auditada.",
        http_status=409,
        docs_anchor="fop-close-409",
    )


def err_sod_violation(case_id: str, actor: str) -> FinOpsError:
    return FinOpsError(
        code="FOP-SOD-403",
        message=(
            f"Violacion de Segregacion de Funciones (SoD) en caso {case_id}: "
            f"el actor '{actor}' no puede aprobar su propia propuesta."
        ),
        error_type="segregation_of_duties_error",
        hint="Asigne un segundo aprobador independiente (controller/CFO) distinto del analista que propuso la resolucion.",
        http_status=403,
        docs_anchor="fop-sod-403",
    )


def err_case_conflict(case_id: str, detail: str) -> FinOpsError:
    return FinOpsError(
        code="FOP-CASE-409",
        message=f"Conflicto de concurrencia o transicion en caso {case_id}: {detail}",
        error_type="case_state_conflict",
        hint="Recargue el caso con GET /v1/cases para obtener el numero de version y estado vigentes antes de reintentar.",
        http_status=409,
        docs_anchor="fop-case-409",
    )


def err_invalid_api_key() -> FinOpsError:
    return FinOpsError(
        code="FOP-AUTH-001",
        message="Cabecera X-API-Key ausente o invalida.",
        error_type="authentication_error",
        hint="Configure X-API-Key con la clave activa definida en FOP_API_KEY.",
        http_status=401,
        docs_anchor="fop-auth-001",
    )


def err_security_misconfigured() -> FinOpsError:
    return FinOpsError(
        code="FOP-CFG-503",
        message="Servicio en modo fail-closed: falta FOP_API_KEY con FOP_ENV=prod.",
        error_type="configuration_error",
        hint="Defina FOP_API_KEY en el entorno de produccion antes de exponer la API.",
        http_status=503,
        docs_anchor="fop-cfg-503",
    )


def err_invalid_payload(message: str, *, hint: str | None = None, http_status: int = 400) -> FinOpsError:
    return FinOpsError(
        code="FOP-PAYLOAD-001",
        message=message,
        error_type="validation_error",
        hint=hint or "Verifique el formato JSON, los tipos exactos (importes como cadena) y campos obligatorios.",
        http_status=http_status,
        docs_anchor="fop-payload-001",
    )


def err_not_found(resource: str, *, hint: str | None = None) -> FinOpsError:
    return FinOpsError(
        code="FOP-NOTFOUND-404",
        message=f"Recurso no encontrado: {resource}",
        error_type="not_found",
        hint=hint or "Consulte los identificadores disponibles mediante GET /v1/cases o GET /v1/kpis.",
        http_status=404,
        docs_anchor="fop-notfound-404",
    )
