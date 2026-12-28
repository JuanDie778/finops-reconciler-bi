"""Deterministic parser & formatter for Spanish AEB Norma 43 (Cuaderno 43) fixed-width 80-char files.

Supports records:
- 11: Account header (bank, branch, account, opening date/balance, currency)
- 22: Main movement record (operation date, value date, debit/credit flag 1/2, 14-digit cents, refs)
- 23: Complementary concept lines (up to 5 per movement: counterparty + concept text)
- 33: Account footer with mandatory checksum reconciliation:
      debit_count, credit_count, total_debits, total_credits,
      and opening_balance + total_credits - total_debits == closing_balance
- 88: File trailer verifying total record count (excluding record 88)
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

from finops_reconciler_bi.domain.models import BankStatementHeader, CanonicalBankTxn
from finops_reconciler_bi.domain.money import cents_to_decimal, decimal_to_cents
from finops_reconciler_bi.domain.vendor_norm import resolve_vendor_group
from finops_reconciler_bi.errors import err_bank_checksum_mismatch
from finops_reconciler_bi.ingest.sign_detector import assign_statement_dedup_keys

_ISO_NUMERIC_CCY: dict[str, str] = {
    "978": "EUR",
    "840": "USD",
    "826": "GBP",
    "756": "CHF",
}
_CCY_TO_NUMERIC: dict[str, str] = {v: k for k, v in _ISO_NUMERIC_CCY.items()}


def _parse_yymmdd(raw: str, source: str, lineno: int) -> date:
    if len(raw) != 6 or not raw.isdigit():
        raise err_bank_checksum_mismatch(
            source, f"Fecha YYMMDD invalida '{raw}' en linea {lineno}."
        )
    yy = int(raw[0:2])
    mm = int(raw[2:4])
    dd = int(raw[4:6])
    year = 2000 + yy if yy < 80 else 1900 + yy
    try:
        return date(year, mm, dd)
    except ValueError as exc:
        raise err_bank_checksum_mismatch(
            source, f"Fecha imposible '{raw}' en linea {lineno}."
        ) from exc


def _parse_signed_cents(sign_code: str, digits14: str, source: str, lineno: int) -> int:
    if sign_code not in ("1", "2") or not digits14.isdigit():
        raise err_bank_checksum_mismatch(
            source,
            f"Importe o signo Norma 43 invalido (signo={sign_code!r}, raw={digits14!r}) en linea {lineno}.",
        )
    cents = int(digits14)
    return -cents if sign_code == "1" else cents


def _extract_counterparty_and_concept(lines23: list[tuple[str, str]]) -> tuple[str, str]:
    """Extract counterparty and concept text from Norma 43 record 23 complementary lines (2301-2305)."""
    if not lines23:
        return ("", "")

    # Scan all 2301-2305 fields for explicit Spanish/SEPA counterparty prefixes first
    counterparty = ""
    for c1, c2 in lines23:
        for field_raw in (c1, c2):
            stripped = field_raw.strip()
            upper = stripped.upper()
            if upper.startswith("ORD:") or upper.startswith("BEN:"):
                counterparty = stripped[4:].strip()
                break
            if upper.startswith("PAYEE:"):
                counterparty = stripped[6:].strip()
                break
        if counterparty:
            break

    # Fallback: first non-empty concept1 (or concept2) in 2301
    if not counterparty:
        first_c1, first_c2 = lines23[0]
        counterparty = first_c1.strip() or first_c2.strip()

    parts = [part.strip() for pair in lines23 for part in pair if part.strip()]
    concept = " | ".join(parts)
    return (counterparty, concept)


def parse_norma43_text(
    content: str,
    *,
    source_file: str = "statement.n43",
    verify_checksum: bool = True,
    alias_map: dict[str, str] | None = None,
) -> tuple[list[BankStatementHeader], list[CanonicalBankTxn]]:
    """Parse an AEB Norma 43 statement string into headers and canonical signed transactions.

    Raises:
        FinOpsError (FOP-BANK-001): if checksums, record counts, or opening+credits-debits==closing fail.
    """
    raw_lines = [ln.rstrip("\r\n") for ln in content.splitlines() if ln.strip()]
    if not raw_lines:
        raise err_bank_checksum_mismatch(source_file, "Fichero Norma 43 vacio.")

    headers: list[BankStatementHeader] = []
    all_txns: list[CanonicalBankTxn] = []

    current_header: dict[str, object] | None = None
    current_txns: list[CanonicalBankTxn] = []
    pending_23_target_idx: int | None = None
    pending_23_lines: list[tuple[str, str]] = []
    records_before_88 = 0
    saw_88 = False

    def _flush_pending_23() -> None:
        nonlocal pending_23_target_idx, pending_23_lines
        if pending_23_target_idx is not None and pending_23_lines:
            txn = current_txns[pending_23_target_idx]
            cp, concept = _extract_counterparty_and_concept(pending_23_lines)
            v_key, v_grp, _ = resolve_vendor_group(cp, alias_map)
            current_txns[pending_23_target_idx] = txn.model_copy(
                update={
                    "counterparty_raw": cp,
                    "vendor_key": v_key,
                    "vendor_group": v_grp,
                    "concept": concept,
                }
            )
        pending_23_target_idx = None
        pending_23_lines = []

    for lineno, line in enumerate(raw_lines, start=1):
        if len(line) < 80:
            line = line.ljust(80)
        rec_type = line[0:2]
        if saw_88 and verify_checksum:
            raise err_bank_checksum_mismatch(
                source_file,
                f"Registro '{rec_type}' inesperado en linea {lineno} despues del fin de archivo 88.",
            )

        if rec_type == "11":
            _flush_pending_23()
            if current_header is not None:
                raise err_bank_checksum_mismatch(
                    source_file,
                    f"Nueva cabecera 11 en linea {lineno} sin registro de cierre 33 previo.",
                )
            records_before_88 += 1
            entity = line[2:6]
            branch = line[6:10]
            acct_num = line[10:20]
            stmt_from = _parse_yymmdd(line[20:26], source_file, lineno)
            stmt_to = _parse_yymmdd(line[26:32], source_file, lineno)
            open_cents = _parse_signed_cents(line[32:33], line[33:47], source_file, lineno)
            ccy_code = line[47:50].strip()
            currency = _ISO_NUMERIC_CCY.get(ccy_code, "EUR")
            account_id = f"ES-N43-{entity}-{branch}-{acct_num}"
            current_header = {
                "account_id": account_id,
                "iban": f"ES00{entity}{branch}00{acct_num}",
                "entity_branch_acct": f"{entity}{branch}{acct_num}",
                "currency": currency,
                "opening_cents": open_cents,
                "statement_from": stmt_from,
                "statement_to": stmt_to,
            }
            current_txns = []

        elif rec_type == "22":
            _flush_pending_23()
            if current_header is None:
                raise err_bank_checksum_mismatch(
                    source_file, f"Registro movimiento 22 en linea {lineno} sin cabecera 11."
                )
            records_before_88 += 1
            op_date = _parse_yymmdd(line[10:16], source_file, lineno)
            val_date = _parse_yymmdd(line[16:22], source_file, lineno)
            sign_code = line[27:28]
            signed_cents = _parse_signed_cents(sign_code, line[28:42], source_file, lineno)
            doc_num = line[42:52].strip()
            ref1 = line[52:64].strip()
            ref2 = line[64:80].strip()
            bank_ref = ref1 or doc_num or ref2
            e2e = ref2 or ref1
            direction: Literal["CREDIT", "DEBIT"] = "DEBIT" if sign_code == "1" else "CREDIT"

            txn = CanonicalBankTxn(
                txn_id=f"n43-{Path(source_file).stem}-{len(all_txns) + len(current_txns) + 1:04d}",
                dedup_key="",
                account_id=str(current_header["account_id"]),
                booking_date=op_date,
                value_date=val_date,
                amount=cents_to_decimal(signed_cents),
                amount_cents=signed_cents,
                currency=str(current_header["currency"]),
                direction=direction,
                bank_ref=bank_ref,
                end_to_end_id=e2e,
                counterparty_raw="",
                vendor_key="UNKNOWN",
                vendor_group="UNKNOWN",
                concept="",
                source_format="norma43",
                source_file=source_file,
            )
            current_txns.append(txn)
            pending_23_target_idx = len(current_txns) - 1
            pending_23_lines = []

        elif rec_type == "23":
            if pending_23_target_idx is None:
                raise err_bank_checksum_mismatch(
                    source_file, f"Registro concepto 23 huerfano en linea {lineno}."
                )
            records_before_88 += 1
            pending_23_lines.append((line[4:42], line[42:80]))

        elif rec_type == "33":
            _flush_pending_23()
            if current_header is None:
                raise err_bank_checksum_mismatch(
                    source_file, f"Registro cierre 33 en linea {lineno} sin cabecera 11."
                )
            records_before_88 += 1
            footer_eba = line[2:20]
            debit_cnt_raw = line[20:25]
            debit_sum_raw = line[25:39]
            credit_cnt_raw = line[39:44]
            credit_sum_raw = line[44:58]
            close_cents = _parse_signed_cents(line[58:59], line[59:73], source_file, lineno)
            footer_ccy_raw = line[73:76].strip()

            if not (
                debit_cnt_raw.isdigit()
                and debit_sum_raw.isdigit()
                and credit_cnt_raw.isdigit()
                and credit_sum_raw.isdigit()
            ):
                raise err_bank_checksum_mismatch(
                    source_file, f"Totales numericos corruptos en registro 33 linea {lineno}."
                )

            reported_debit_cnt = int(debit_cnt_raw)
            reported_debit_cents = int(debit_sum_raw)
            reported_credit_cnt = int(credit_cnt_raw)
            reported_credit_cents = int(credit_sum_raw)

            actual_debits = [-t.amount_cents for t in current_txns if t.direction == "DEBIT"]
            actual_credits = [t.amount_cents for t in current_txns if t.direction == "CREDIT"]
            actual_debit_cnt = len(actual_debits)
            actual_debit_cents = sum(actual_debits)
            actual_credit_cnt = len(actual_credits)
            actual_credit_cents = sum(actual_credits)
            open_cents = int(current_header["opening_cents"])  # type: ignore[arg-type]
            computed_close_cents = open_cents + actual_credit_cents - actual_debit_cents

            if verify_checksum:
                if footer_eba != current_header["entity_branch_acct"]:
                    raise err_bank_checksum_mismatch(
                        source_file,
                        f"Cuenta en registro 33 ({footer_eba}) no coincide con cabecera 11 ({current_header['entity_branch_acct']}).",
                    )
                if footer_ccy_raw and _ISO_NUMERIC_CCY.get(footer_ccy_raw, footer_ccy_raw) != current_header["currency"]:
                    raise err_bank_checksum_mismatch(
                        source_file,
                        f"Divisa en registro 33 ({footer_ccy_raw}) no coincide con cabecera 11 ({current_header['currency']}).",
                    )
                if actual_debit_cnt != reported_debit_cnt or actual_credit_cnt != reported_credit_cnt:
                    raise err_bank_checksum_mismatch(
                        source_file,
                        (
                            f"Descuadre de conteo de apuntes en registro 33: "
                            f"debe real={actual_debit_cnt} vs pie={reported_debit_cnt}, "
                            f"haber real={actual_credit_cnt} vs pie={reported_credit_cnt}."
                        ),
                    )
                if actual_debit_cents != reported_debit_cents or actual_credit_cents != reported_credit_cents:
                    raise err_bank_checksum_mismatch(
                        source_file,
                        (
                            f"Descuadre de sumas en registro 33: "
                            f"debe real={cents_to_decimal(actual_debit_cents)} vs pie={cents_to_decimal(reported_debit_cents)}, "
                            f"haber real={cents_to_decimal(actual_credit_cents)} vs pie={cents_to_decimal(reported_credit_cents)}."
                        ),
                    )
                if computed_close_cents != close_cents:
                    raise err_bank_checksum_mismatch(
                        source_file,
                        (
                            f"Saldo final no cuadra en registro 33: "
                            f"apertura({cents_to_decimal(open_cents)}) + haber({cents_to_decimal(actual_credit_cents)}) "
                            f"- debe({cents_to_decimal(actual_debit_cents)}) = {cents_to_decimal(computed_close_cents)} "
                            f"!= cierre reportado({cents_to_decimal(close_cents)})."
                        ),
                    )

            headers.append(
                BankStatementHeader(
                    account_id=str(current_header["account_id"]),
                    iban=str(current_header["iban"]),
                    currency=str(current_header["currency"]),
                    opening_balance=cents_to_decimal(open_cents),
                    closing_balance=cents_to_decimal(close_cents),
                    total_debits=cents_to_decimal(actual_debit_cents),
                    total_credits=cents_to_decimal(actual_credit_cents),
                    debit_count=actual_debit_cnt,
                    credit_count=actual_credit_cnt,
                    statement_from=current_header["statement_from"],  # type: ignore[arg-type]
                    statement_to=current_header["statement_to"],  # type: ignore[arg-type]
                    source_format="norma43",
                    source_file=source_file,
                    checksum_verified=verify_checksum,
                )
            )
            all_txns.extend(assign_statement_dedup_keys(current_txns))
            current_header = None
            current_txns = []

        elif rec_type == "88":
            _flush_pending_23()
            saw_88 = True
            if verify_checksum:
                cnt_field = line[20:26]
                if not cnt_field.isdigit():
                    raise err_bank_checksum_mismatch(
                        source_file, f"Contador de registros invalido en cierre 88 linea {lineno}."
                    )
                reported_total = int(cnt_field)
                if reported_total != records_before_88:
                    raise err_bank_checksum_mismatch(
                        source_file,
                        f"Registro 88 reporta {reported_total} registros pero se leyeron {records_before_88}.",
                    )

        else:
            raise err_bank_checksum_mismatch(
                source_file, f"Tipo de registro Norma 43 desconocido '{rec_type}' en linea {lineno}."
            )

    _flush_pending_23()
    if current_header is not None and verify_checksum:
        raise err_bank_checksum_mismatch(
            source_file,
            f"Extracto truncado: falta registro 33 de cierre para cuenta {current_header['account_id']}.",
        )
    if not headers and verify_checksum:
        raise err_bank_checksum_mismatch(source_file, "Fichero Norma 43 sin ninguna cuenta (11/33).")
    if not saw_88 and verify_checksum:
        raise err_bank_checksum_mismatch(
            source_file, "Fichero Norma 43 incompleto: falta registro 88 de fin de archivo."
        )

    return (headers, all_txns)


def parse_norma43_file(
    path: Path | str,
    *,
    verify_checksum: bool = True,
    alias_map: dict[str, str] | None = None,
) -> tuple[list[BankStatementHeader], list[CanonicalBankTxn]]:
    file_path = Path(path)
    raw_bytes = file_path.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw_bytes.decode("latin-1", errors="replace")
    return parse_norma43_text(
        text,
        source_file=file_path.name,
        verify_checksum=verify_checksum,
        alias_map=alias_map,
    )


def format_norma43_statement(
    *,
    entity: str,
    branch: str,
    account_number: str,
    owner_name: str,
    statement_from: date,
    statement_to: date,
    opening_balance: Decimal,
    movements: list[dict[str, object]],
    currency: str = "EUR",
    corrupt_closing_cents_delta: int = 0,
) -> str:
    """Build a valid 80-char AEB Norma 43 file (with optional controlled checksum delta for testing)."""
    ccy_num = _CCY_TO_NUMERIC.get(currency.upper(), "978")
    open_cents = decimal_to_cents(opening_balance)
    open_sign = "1" if open_cents < 0 else "2"
    lines: list[str] = []

    rec11 = (
        "11"
        f"{entity[:4].zfill(4)}"
        f"{branch[:4].zfill(4)}"
        f"{account_number[:10].zfill(10)}"
        f"{statement_from.strftime('%y%m%d')}"
        f"{statement_to.strftime('%y%m%d')}"
        f"{open_sign}"
        f"{abs(open_cents):014d}"
        f"{ccy_num}"
        "3"
        f"{owner_name[:26].ljust(26)}"
        "   "
    )
    assert len(rec11) == 80
    lines.append(rec11)

    debit_cnt = 0
    debit_cents_total = 0
    credit_cnt = 0
    credit_cents_total = 0

    for mv in movements:
        op_date: date = mv["booking_date"]  # type: ignore[assignment]
        val_date: date = mv.get("value_date", op_date)  # type: ignore[assignment]
        amt: Decimal = mv["amount"]  # type: ignore[assignment]
        amt_cents = decimal_to_cents(amt)
        if amt_cents < 0:
            sign_code = "1"
            debit_cnt += 1
            debit_cents_total += abs(amt_cents)
        else:
            sign_code = "2"
            credit_cnt += 1
            credit_cents_total += abs(amt_cents)

        doc_num = str(mv.get("doc_num", ""))[:10].ljust(10)
        ref1 = str(mv.get("bank_ref", ""))[:12].ljust(12)
        ref2 = str(mv.get("end_to_end_id", ""))[:16].ljust(16)
        rec22 = (
            "22"
            "    "
            f"{branch[:4].zfill(4)}"
            f"{op_date.strftime('%y%m%d')}"
            f"{val_date.strftime('%y%m%d')}"
            "04"
            "001"
            f"{sign_code}"
            f"{abs(amt_cents):014d}"
            f"{doc_num}"
            f"{ref1}"
            f"{ref2}"
        )
        assert len(rec22) == 80
        lines.append(rec22)

        counterparty = str(mv.get("counterparty", ""))[:38].ljust(38)
        concept = str(mv.get("concept", ""))[:38].ljust(38)
        rec23 = f"2301{counterparty}{concept}"
        assert len(rec23) == 80
        lines.append(rec23)

    closing_cents = open_cents + credit_cents_total - debit_cents_total + corrupt_closing_cents_delta
    close_sign = "1" if closing_cents < 0 else "2"
    rec33 = (
        "33"
        f"{entity[:4].zfill(4)}"
        f"{branch[:4].zfill(4)}"
        f"{account_number[:10].zfill(10)}"
        f"{debit_cnt:05d}"
        f"{debit_cents_total:014d}"
        f"{credit_cnt:05d}"
        f"{credit_cents_total:014d}"
        f"{close_sign}"
        f"{abs(closing_cents):014d}"
        f"{ccy_num}"
        "    "
    )
    assert len(rec33) == 80
    lines.append(rec33)

    rec88 = f"88{'9' * 18}{len(lines):06d}{' ' * 54}"
    assert len(rec88) == 80
    lines.append(rec88)

    return "\n".join(lines) + "\n"
