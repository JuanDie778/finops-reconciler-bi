"""Deterministic ISO 20022 SEPA CAMT.053 XML parser with anti-XXE guard and OPBD/CLBD balance check."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from finops_reconciler_bi.domain.models import BankStatementHeader, CanonicalBankTxn
from finops_reconciler_bi.domain.money import decimal_to_cents, quantize_cents
from finops_reconciler_bi.domain.vendor_norm import normalize_vendor_key, resolve_vendor_group
from finops_reconciler_bi.errors import err_bank_checksum_mismatch, err_bank_xml_security
from finops_reconciler_bi.ingest.sign_detector import assign_statement_dedup_keys

_XXE_PATTERN = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_child(elem: ET.Element | None, name: str) -> ET.Element | None:
    if elem is None:
        return None
    for child in elem:
        if _local_name(child.tag) == name:
            return child
    return None


def _find_children(elem: ET.Element | None, name: str) -> list[ET.Element]:
    if elem is None:
        return []
    return [child for child in elem if _local_name(child.tag) == name]


def _find_path(elem: ET.Element | None, *parts: str) -> ET.Element | None:
    cur = elem
    for part in parts:
        cur = _find_child(cur, part)
        if cur is None:
            return None
    return cur


def _text(elem: ET.Element | None) -> str:
    if elem is None or elem.text is None:
        return ""
    return elem.text.strip()


def _dedup_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = cleaned.upper()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _clean_ref(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.upper() == "NOTPROVIDED":
        return ""
    return cleaned


def _dedup_counterparties(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        cleaned = raw.strip()
        if not cleaned:
            continue
        norm = normalize_vendor_key(cleaned)
        key = norm if norm != "UNKNOWN" else cleaned.upper()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _extract_party_name(tx_dtls: ET.Element, role: str) -> str:
    return _text(_find_path(tx_dtls, "RltdPties", role, "Nm")) or _text(
        _find_path(tx_dtls, "RltdPties", role, "Pty", "Nm")
    )


def _extract_tx_counterparty(tx_dtls: ET.Element, default_direction: Literal["CREDIT", "DEBIT"]) -> str:
    tx_ind = _text(_find_child(tx_dtls, "CdtDbtInd")).upper()
    tx_direction = "DEBIT" if tx_ind == "DBIT" else ("CREDIT" if tx_ind == "CRDT" else default_direction)
    roles = (
        ("Cdtr", "UltmtCdtr", "Dbtr", "UltmtDbtr")
        if tx_direction == "DEBIT"
        else ("Dbtr", "UltmtDbtr", "Cdtr", "UltmtCdtr")
    )
    for role in roles:
        name = _extract_party_name(tx_dtls, role)
        if name:
            return name
    return ""


def _resolve_aggregated_vendor(
    counterparties: list[str],
    alias_map: dict[str, str] | None = None,
) -> tuple[str, str]:
    if not counterparties:
        return ("UNKNOWN", "UNKNOWN")
    if len(counterparties) == 1:
        vk, vg, _ = resolve_vendor_group(counterparties[0], alias_map)
        return (vk, vg)
    resolved = [resolve_vendor_group(cp, alias_map) for cp in counterparties]
    keys = _dedup_preserve_order([vk for vk, _, _ in resolved if vk != "UNKNOWN"])
    groups = _dedup_preserve_order([vg for _, vg, _ in resolved if vg != "UNKNOWN"])
    v_key = " | ".join(keys) if keys else "UNKNOWN"
    if len(groups) == 1:
        v_grp = groups[0]
    elif groups:
        v_grp = " | ".join(groups)
    else:
        v_grp = "UNKNOWN"
    return (v_key, v_grp)


def _parse_iso_date(raw: str, tz_name: str = "Europe/Madrid") -> tuple[date, str | None]:
    cleaned = raw.strip()
    if len(cleaned) == 10:
        return (date.fromisoformat(cleaned), None)
    # ISO datetime with timezone (e.g. 2026-03-31T22:30:00Z -> Europe/Madrid 2026-04-01)
    iso = cleaned.replace("Z", "+00:00")
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is not None:
        local_dt = dt.astimezone(ZoneInfo(tz_name))
        return (local_dt.date(), cleaned)
    return (dt.date(), None)


def parse_camt053_xml(
    xml_content: str | bytes,
    *,
    source_file: str = "statement.xml",
    verify_balance: bool = True,
    local_timezone: str = "Europe/Madrid",
    alias_map: dict[str, str] | None = None,
) -> tuple[list[BankStatementHeader], list[CanonicalBankTxn]]:
    """Parse an ISO 20022 SEPA CAMT.053 XML document safely (anti-XXE + OPBD/CLBD balance identity)."""
    text = xml_content.decode("utf-8-sig") if isinstance(xml_content, bytes) else xml_content
    if not text.strip():
        raise err_bank_checksum_mismatch(source_file, "Fichero XML CAMT.053 vacio.")

    if _XXE_PATTERN.search(text):
        raise err_bank_xml_security(source_file)

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise err_bank_checksum_mismatch(source_file, f"XML mal formado: {exc}") from exc

    bk_to_cstmr = _find_child(root, "BkToCstmrStmt")
    if bk_to_cstmr is None:
        raise err_bank_checksum_mismatch(source_file, "Falta nodo <BkToCstmrStmt> en CAMT.053.")

    stmts = _find_children(bk_to_cstmr, "Stmt")
    if not stmts:
        raise err_bank_checksum_mismatch(source_file, "No se encontraron bloques <Stmt> en CAMT.053.")

    headers: list[BankStatementHeader] = []
    all_txns: list[CanonicalBankTxn] = []

    for stmt_idx, stmt in enumerate(stmts, start=1):
        iban = _text(_find_path(stmt, "Acct", "Id", "IBAN"))
        other_id = _text(_find_path(stmt, "Acct", "Id", "Othr", "Id"))
        account_id = iban or other_id or f"CAMT-ACCT-{stmt_idx}"
        acct_ccy = _text(_find_path(stmt, "Acct", "Ccy")) or "EUR"

        opening_bal: Decimal | None = None
        opening_code: str = ""
        closing_bal: Decimal | None = None
        closing_code: str = ""
        open_date: date | None = None
        close_date: date | None = None

        for bal in _find_children(stmt, "Bal"):
            code = _text(_find_path(bal, "Tp", "CdOrPrtry", "Cd")).upper()
            amt_node = _find_child(bal, "Amt")
            ind = _text(_find_child(bal, "CdtDbtInd")).upper()
            dt_raw = _text(_find_path(bal, "Dt", "Dt")) or _text(_find_path(bal, "Dt", "DtTm"))
            if amt_node is None or not _text(amt_node):
                continue
            if ind not in ("CRDT", "DBIT"):
                raise err_bank_checksum_mismatch(
                    source_file,
                    f"Cuenta {account_id}: saldo <Bal> ({code}) con <CdtDbtInd> invalido: {ind!r}.",
                )
            try:
                amt = quantize_cents(_text(amt_node))
            except (ValueError, TypeError) as exc:
                raise err_bank_checksum_mismatch(
                    source_file,
                    f"Cuenta {account_id}: importe invalido en saldo <Bal> ({code}): {_text(amt_node)!r}.",
                ) from exc
            signed_amt = -amt if ind == "DBIT" else amt
            try:
                parsed_dt = _parse_iso_date(dt_raw, local_timezone)[0] if dt_raw else None
            except ValueError as exc:
                raise err_bank_checksum_mismatch(
                    source_file,
                    f"Cuenta {account_id}: fecha invalida en saldo <Bal> ({code}): {dt_raw!r}.",
                ) from exc
            # ISO 20022 precedence: OPBD > PRCD for opening; CLBD (Closing Booked) > CLAV (Closing Available)
            if code == "OPBD" or (code == "PRCD" and opening_code != "OPBD"):
                opening_bal = signed_amt
                opening_code = code
                open_date = parsed_dt
            elif code == "CLBD" or (code == "CLAV" and closing_code != "CLBD"):
                closing_bal = signed_amt
                closing_code = code
                close_date = parsed_dt

        if opening_bal is None or closing_bal is None:
            raise err_bank_checksum_mismatch(
                source_file,
                f"Cuenta {account_id}: faltan saldos obligatorios OPBD y/o CLBD en CAMT.053.",
            )

        stmt_txns: list[CanonicalBankTxn] = []
        total_debits = Decimal("0.00")
        total_credits = Decimal("0.00")
        debit_count = 0
        credit_count = 0

        for idx, ntry in enumerate(_find_children(stmt, "Ntry"), start=1):
            amt_node = _find_child(ntry, "Amt")
            if amt_node is None or not _text(amt_node):
                raise err_bank_checksum_mismatch(
                    source_file, f"Entrada <Ntry> #{idx} sin importe <Amt>."
                )
            ccy = amt_node.attrib.get("Ccy", acct_ccy).strip().upper() or acct_ccy
            ind = _text(_find_child(ntry, "CdtDbtInd")).upper()
            if ind not in ("CRDT", "DBIT"):
                raise err_bank_checksum_mismatch(
                    source_file, f"Entrada <Ntry> #{idx} con <CdtDbtInd> invalido: {ind!r}."
                )
            try:
                mag = quantize_cents(_text(amt_node))
            except (ValueError, TypeError) as exc:
                raise err_bank_checksum_mismatch(
                    source_file, f"Entrada <Ntry> #{idx} con importe <Amt> invalido: {_text(amt_node)!r}."
                ) from exc
            if mag < Decimal("0.00"):
                raise err_bank_checksum_mismatch(
                    source_file, f"Entrada <Ntry> #{idx} con importe negativo inesperado en <Amt>: {mag}."
                )
            if verify_balance and ccy != acct_ccy:
                raise err_bank_checksum_mismatch(
                    source_file,
                    f"Entrada <Ntry> #{idx} en divisa {ccy} distinta de la divisa de cuenta {acct_ccy} (bloqueo multidivisa).",
                )
            direction: Literal["CREDIT", "DEBIT"] = "DEBIT" if ind == "DBIT" else "CREDIT"
            signed = -mag if direction == "DEBIT" else mag
            if direction == "DEBIT":
                total_debits += mag
                debit_count += 1
            else:
                total_credits += mag
                credit_count += 1

            bk_raw = _text(_find_path(ntry, "BookgDt", "Dt")) or _text(
                _find_path(ntry, "BookgDt", "DtTm")
            )
            val_raw = _text(_find_path(ntry, "ValDt", "Dt")) or _text(
                _find_path(ntry, "ValDt", "DtTm")
            )
            if not bk_raw:
                raise err_bank_checksum_mismatch(
                    source_file, f"Entrada <Ntry> #{idx} sin fecha <BookgDt>."
                )
            try:
                booking_date, raw_utc = _parse_iso_date(bk_raw, local_timezone)
                value_date = _parse_iso_date(val_raw, local_timezone)[0] if val_raw else booking_date
            except ValueError as exc:
                raise err_bank_checksum_mismatch(
                    source_file,
                    f"Entrada <Ntry> #{idx} con fecha invalida (BookgDt={bk_raw!r}, ValDt={val_raw!r}).",
                ) from exc

            acct_svcr_ref = _clean_ref(_text(_find_child(ntry, "AcctSvcrRef")))
            ntry_ref = _clean_ref(_text(_find_child(ntry, "NtryRef")))
            tx_dtls_list: list[ET.Element] = []
            raw_btch_pmt_inf_ids: list[str] = []
            raw_btch_msg_ids: list[str] = []
            for ntry_dtls in _find_children(ntry, "NtryDtls"):
                btch = _find_child(ntry_dtls, "Btch")
                if btch is not None:
                    btch_pmt = _clean_ref(_text(_find_child(btch, "PmtInfId")))
                    if btch_pmt:
                        raw_btch_pmt_inf_ids.append(btch_pmt)
                    btch_msg = _clean_ref(_text(_find_child(btch, "MsgId")))
                    if btch_msg:
                        raw_btch_msg_ids.append(btch_msg)
                tx_dtls_list.extend(_find_children(ntry_dtls, "TxDtls"))

            raw_e2e_refs: list[str] = []
            raw_tx_id_refs: list[str] = []
            raw_instr_refs: list[str] = []
            raw_tx_refs_fallback: list[str] = []
            raw_counterparties: list[str] = []
            raw_concepts: list[str] = []

            for tx_dtls in tx_dtls_list:
                e2e_val = _clean_ref(_text(_find_path(tx_dtls, "Refs", "EndToEndId")))
                if e2e_val:
                    raw_e2e_refs.append(e2e_val)
                tx_id_val = _clean_ref(_text(_find_path(tx_dtls, "Refs", "TxId")))
                if tx_id_val:
                    raw_tx_id_refs.append(tx_id_val)
                instr_val = _clean_ref(_text(_find_path(tx_dtls, "Refs", "InstrId")))
                if instr_val:
                    raw_instr_refs.append(instr_val)
                primary_tx_ref = e2e_val or tx_id_val or instr_val
                if primary_tx_ref:
                    raw_tx_refs_fallback.append(primary_tx_ref)

                cp = _extract_tx_counterparty(tx_dtls, direction)
                if cp:
                    raw_counterparties.append(cp)

                tx_concepts: list[str] = []
                rmt_inf = _find_child(tx_dtls, "RmtInf")
                for ustrd in _find_children(rmt_inf, "Ustrd"):
                    ustrd_txt = _text(ustrd)
                    if ustrd_txt:
                        tx_concepts.append(ustrd_txt)
                for strd in _find_children(rmt_inf, "Strd"):
                    cdtr_ref = _text(_find_path(strd, "CdtrRefInf", "Ref"))
                    if cdtr_ref:
                        tx_concepts.append(cdtr_ref)
                    for addtl_rmt in _find_children(strd, "AddtlRmtInf"):
                        addtl_txt = _text(addtl_rmt)
                        if addtl_txt:
                            tx_concepts.append(addtl_txt)
                if not tx_concepts:
                    addtl_tx = _text(_find_child(tx_dtls, "AddtlTxInf"))
                    if addtl_tx:
                        tx_concepts.append(addtl_tx)
                raw_concepts.extend(tx_concepts)

            e2e_unique = _dedup_preserve_order(raw_e2e_refs)
            tx_id_unique = _dedup_preserve_order(raw_tx_id_refs)
            instr_unique = _dedup_preserve_order(raw_instr_refs)
            fallback_unique = _dedup_preserve_order(raw_tx_refs_fallback)
            btch_pmt_ref = " | ".join(_dedup_preserve_order(raw_btch_pmt_inf_ids))
            btch_msg_ref = " | ".join(_dedup_preserve_order(raw_btch_msg_ids))
            entry_level_ref = acct_svcr_ref or btch_pmt_ref or btch_msg_ref or ntry_ref

            tx_id_ref = " | ".join(tx_id_unique)
            e2e_or_instr = " | ".join(_dedup_preserve_order([*e2e_unique, *instr_unique]))
            if entry_level_ref:
                bank_ref = entry_level_ref
                e2e = " | ".join(fallback_unique)
            else:
                bank_ref = tx_id_ref or e2e_or_instr
                e2e = e2e_or_instr

            counterparties_unique = _dedup_counterparties(raw_counterparties)
            counterparty = " | ".join(counterparties_unique)
            concepts_unique = _dedup_preserve_order(raw_concepts)
            concept = " | ".join(concepts_unique) or _text(_find_child(ntry, "AddtlNtryInf"))
            v_key, v_grp = _resolve_aggregated_vendor(counterparties_unique, alias_map)

            stmt_txns.append(
                CanonicalBankTxn(
                    txn_id=f"camt-{Path(source_file).stem}-{stmt_idx}-{idx:04d}",
                    dedup_key="",
                    account_id=account_id,
                    booking_date=booking_date,
                    value_date=value_date,
                    amount=signed,
                    amount_cents=decimal_to_cents(signed),
                    currency=ccy,
                    direction=direction,
                    bank_ref=bank_ref,
                    end_to_end_id=e2e,
                    counterparty_raw=counterparty,
                    vendor_key=v_key,
                    vendor_group=v_grp,
                    concept=concept,
                    source_format="camt053",
                    source_file=source_file,
                    raw_timestamp_utc=raw_utc,
                )
            )

        computed_close = quantize_cents(opening_bal + total_credits - total_debits)
        if verify_balance and computed_close != closing_bal:
            raise err_bank_checksum_mismatch(
                source_file,
                (
                    f"Descuadre CAMT.053 en cuenta {account_id}: "
                    f"OPBD({opening_bal}) + CRDT({total_credits}) - DBIT({total_debits}) = "
                    f"{computed_close} != CLBD({closing_bal})."
                ),
            )

        headers.append(
            BankStatementHeader(
                account_id=account_id,
                iban=iban,
                currency=acct_ccy,
                opening_balance=opening_bal,
                closing_balance=closing_bal,
                total_debits=total_debits,
                total_credits=total_credits,
                debit_count=debit_count,
                credit_count=credit_count,
                statement_from=open_date,
                statement_to=close_date,
                source_format="camt053",
                source_file=source_file,
                checksum_verified=verify_balance,
            )
        )
        all_txns.extend(assign_statement_dedup_keys(stmt_txns))

    return (headers, all_txns)


def parse_camt053_file(
    path: Path | str,
    *,
    verify_balance: bool = True,
    local_timezone: str = "Europe/Madrid",
    alias_map: dict[str, str] | None = None,
) -> tuple[list[BankStatementHeader], list[CanonicalBankTxn]]:
    file_path = Path(path)
    return parse_camt053_xml(
        file_path.read_bytes(),
        source_file=file_path.name,
        verify_balance=verify_balance,
        local_timezone=local_timezone,
        alias_map=alias_map,
    )
