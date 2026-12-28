"""Idempotent Star Schema builder in SQLite (RLock + WAL) with Parquet export & DuckDB verification."""

from __future__ import annotations

import importlib.resources
import json
import sqlite3
import threading
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from finops_reconciler_bi.controls.period_close import (
    PeriodCloseRecord,
    build_period_close_record,
    compute_period_fingerprint,
)
from finops_reconciler_bi.domain.models import (
    BankStatementHeader,
    BudgetMonthlyRow,
    CanonicalBankTxn,
    ControlFinding,
    LedgerEntry,
    QuarantineRow,
    ReconBridge,
)
from finops_reconciler_bi.domain.money import cents_to_decimal, decimal_to_cents
from finops_reconciler_bi.errors import err_invalid_payload, err_not_found, err_post_close_mutation

_PARENTS = Path(__file__).resolve().parents
_SQL_DIR: Path | None = (_PARENTS[3] / "sql") if len(_PARENTS) > 3 else None
PACKAGED_SQL_PACKAGE = "finops_reconciler_bi.warehouse"


def _load_sql_script(filename: str) -> str:
    """Load SQL DDL/view script via importlib.resources with repo sql/ fallback."""
    try:
        resource = importlib.resources.files(PACKAGED_SQL_PACKAGE).joinpath("sql", filename)
        if resource.is_file():
            return resource.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, TypeError):
        pass
    if _SQL_DIR is not None:
        repo_path = _SQL_DIR / filename
        if repo_path.is_file():
            return repo_path.read_text(encoding="utf-8")
    raise FileNotFoundError(
        f"SQL resource {filename!r} not found in package {PACKAGED_SQL_PACKAGE!r} or {_SQL_DIR}."
    )

STAR_EXPORT_TABLES: tuple[str, ...] = (
    "dim_date",
    "dim_vendor",
    "dim_account",
    "dim_department",
    "fact_ledger_entries",
    "fact_bank_movements",
    "fact_reconciliation_bridges",
    "fact_budget_monthly",
    "fact_spend_audit_findings",
    "quarantine_records",
    "period_closes",
)


def _date_row(dt: date) -> tuple[str, int, int, int, str, str, int]:
    q = (dt.month - 1) // 3 + 1
    return (
        dt.isoformat(),
        dt.year,
        dt.month,
        dt.day,
        dt.strftime("%Y-%m"),
        f"{dt.year}-Q{q}",
        dt.weekday(),
    )


class StarWarehouse:
    """Thread-safe SQLite Star Schema warehouse with monthly close locks and Parquet export."""

    def __init__(self, db_path: Path | str = ":memory:", *, read_only: bool = False) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self._read_only = bool(read_only)
        self.db_path = Path(db_path) if not self._is_memory else Path(":memory:")
        if not self._is_memory and not self._read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        if self._read_only and not self._is_memory:
            uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, timeout=15.0, check_same_thread=False)
        else:
            self._conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._configure()
            if not self._read_only:
                self._init_schema()
        except Exception:
            self._conn.close()
            raise

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def _configure(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000;")
            if self._read_only:
                self._conn.execute("PRAGMA query_only=ON;")
                return
            if not self._is_memory:
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")

    def _init_schema(self) -> None:
        ddl_sql = _load_sql_script("star_schema.sql")
        views_sql = _load_sql_script("semantic_views.sql")
        with self._lock:
            self._conn.executescript(ddl_sql)
            self._conn.executescript(views_sql)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def is_period_closed(self, period_ym: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM period_closes WHERE period_ym = ?",
                (period_ym,),
            ).fetchone()
            return row is not None and row["status"] == "CLOSED"

    def assert_period_open(
        self,
        period_ym: str,
        entity_ref: str,
        *,
        enforce_close_lock: bool = True,
    ) -> None:
        if enforce_close_lock and self.is_period_closed(period_ym):
            raise err_post_close_mutation(period_ym, entity_ref)

    def _ensure_date(self, dt: date) -> None:
        self._conn.execute(
            """
            INSERT OR IGNORE INTO dim_date
                (date_key, year, month, day, year_month, quarter, day_of_week)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            _date_row(dt),
        )

    def _ensure_vendor(
        self,
        vendor_key: str,
        vendor_group: str,
        display_name: str,
        *,
        is_statutory: bool = False,
    ) -> None:
        vk = vendor_key or "UNKNOWN"
        vg = vendor_group or vk
        disp = display_name or vk
        self._conn.execute(
            """
            INSERT INTO dim_vendor (vendor_key, vendor_group, display_name, is_statutory)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(vendor_key) DO UPDATE SET
                vendor_group = excluded.vendor_group,
                is_statutory = MAX(dim_vendor.is_statutory, excluded.is_statutory)
            """,
            (vk, vg, disp, 1 if is_statutory else 0),
        )

    def _ensure_department(self, department_id: str, department_name: str) -> None:
        did = department_id or "UNASSIGNED"
        dname = department_name or did
        self._conn.execute(
            """
            INSERT INTO dim_department (department_id, department_name)
            VALUES (?, ?)
            ON CONFLICT(department_id) DO UPDATE SET
                department_name = excluded.department_name
            """,
            (did, dname),
        )

    def _ensure_account_placeholder(self, account_id: str, currency: str = "EUR") -> None:
        self._conn.execute(
            """
            INSERT OR IGNORE INTO dim_account
                (account_id, iban, currency, source_format, opening_balance_cents, closing_balance_cents, checksum_verified)
            VALUES (?, '', ?, 'ledger_ref', 0, 0, 1)
            """,
            (account_id, currency),
        )

    def upsert_bank_headers(self, headers: list[BankStatementHeader]) -> int:
        with self._lock:
            for h in headers:
                self._conn.execute(
                    """
                    INSERT INTO dim_account
                        (account_id, iban, currency, source_format, opening_balance_cents, closing_balance_cents, checksum_verified)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id) DO UPDATE SET
                        iban = excluded.iban,
                        currency = excluded.currency,
                        source_format = excluded.source_format,
                        opening_balance_cents = excluded.opening_balance_cents,
                        closing_balance_cents = excluded.closing_balance_cents,
                        checksum_verified = excluded.checksum_verified
                    """,
                    (
                        h.account_id,
                        h.iban,
                        h.currency,
                        h.source_format,
                        decimal_to_cents(h.opening_balance),
                        decimal_to_cents(h.closing_balance),
                        1 if h.checksum_verified else 0,
                    ),
                )
            self._conn.commit()
            return len(headers)

    def upsert_bank_movements(
        self,
        txns: list[CanonicalBankTxn],
        *,
        enforce_close_lock: bool = True,
    ) -> int:
        """Idempotently load bank movements by dedup_key, blocking writes into closed months."""
        with self._lock:
            for txn in txns:
                self.assert_period_open(
                    txn.period_ym,
                    f"bank_txn:{txn.txn_id}",
                    enforce_close_lock=enforce_close_lock,
                )
            inserted = 0
            for txn in txns:
                self._ensure_date(txn.booking_date)
                self._ensure_vendor(txn.vendor_key, txn.vendor_group, txn.counterparty_raw or txn.vendor_key)
                self._ensure_account_placeholder(txn.account_id, txn.currency)
                cur = self._conn.execute(
                    """
                    INSERT INTO fact_bank_movements (
                        txn_id, dedup_key, account_id, booking_date, value_date, period_ym,
                        amount_cents, currency, direction, bank_ref, end_to_end_id,
                        counterparty_raw, vendor_key, vendor_group, concept, source_format,
                        source_file, raw_timestamp_utc, classification, transfer_pair_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dedup_key) DO UPDATE SET
                        classification = excluded.classification,
                        transfer_pair_id = excluded.transfer_pair_id
                    """,
                    (
                        txn.txn_id,
                        txn.dedup_key,
                        txn.account_id,
                        txn.booking_date.isoformat(),
                        txn.value_date.isoformat() if txn.value_date else None,
                        txn.period_ym,
                        txn.amount_cents,
                        txn.currency,
                        txn.direction,
                        txn.bank_ref,
                        txn.end_to_end_id,
                        txn.counterparty_raw,
                        txn.vendor_key,
                        txn.vendor_group,
                        txn.concept,
                        txn.source_format,
                        txn.source_file,
                        txn.raw_timestamp_utc,
                        txn.classification,
                        txn.transfer_pair_id,
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
            self._conn.commit()
            return inserted

    def upsert_ledger_entries(
        self,
        entries: list[LedgerEntry],
        *,
        enforce_close_lock: bool = True,
    ) -> int:
        """Idempotently load ERP ledger entries, raising FOP-CLOSE-409 on closed periods."""
        with self._lock:
            for entry in entries:
                self.assert_period_open(
                    entry.period_ym,
                    f"ledger_entry:{entry.entry_id}",
                    enforce_close_lock=enforce_close_lock,
                )
            for entry in entries:
                self._ensure_date(entry.booking_date)
                self._ensure_vendor(entry.vendor_key, entry.vendor_group, entry.vendor_raw or entry.vendor_key)
                self._ensure_department(entry.department_id, entry.department_name)
                self._ensure_account_placeholder(entry.account_id, entry.currency)
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO fact_ledger_entries (
                        entry_id, doc_type, account_id, booking_date, due_date, payment_date,
                        period_ym, amount_cents, currency, po_number, po_amount_cents,
                        invoice_ref, payment_ref, vendor_key, vendor_group, department_id,
                        payment_method, batch_ref, classification, is_sentinel, source_file
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.entry_id,
                        entry.doc_type,
                        entry.account_id,
                        entry.booking_date.isoformat(),
                        entry.due_date.isoformat() if entry.due_date else None,
                        entry.payment_date.isoformat() if entry.payment_date else None,
                        entry.period_ym,
                        entry.amount_cents,
                        entry.currency,
                        entry.po_number,
                        decimal_to_cents(entry.po_amount) if entry.po_amount is not None else None,
                        entry.invoice_ref,
                        entry.payment_ref,
                        entry.vendor_key,
                        entry.vendor_group,
                        entry.department_id,
                        entry.payment_method,
                        entry.batch_ref,
                        entry.classification,
                        1 if entry.is_sentinel else 0,
                        entry.source_file,
                    ),
                )
            self._conn.commit()
            return len(entries)

    def upsert_budgets(
        self,
        budgets: list[BudgetMonthlyRow],
        *,
        enforce_close_lock: bool = True,
    ) -> int:
        with self._lock:
            for b in budgets:
                self.assert_period_open(
                    b.year_month,
                    f"budget:{b.year_month}:{b.department_id}",
                    enforce_close_lock=enforce_close_lock,
                )
            for b in budgets:
                month_start = date.fromisoformat(f"{b.year_month}-01")
                self._ensure_date(month_start)
                self._ensure_department(b.department_id, b.department_name)
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO fact_budget_monthly
                        (year_month, month_start_date, department_id, budget_cents, currency)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (b.year_month, month_start.isoformat(), b.department_id, b.budget_cents, b.currency),
                )
            self._conn.commit()
            return len(budgets)

    def replace_reconciliation_bridges(self, bridges: list[ReconBridge]) -> int:
        with self._lock:
            self._conn.execute("DELETE FROM fact_reconciliation_bridges")
            for br in bridges:
                self._conn.execute(
                    """
                    INSERT INTO fact_reconciliation_bridges (
                        bridge_id, status, ledger_entry_ids_json, bank_txn_ids_json,
                        ledger_amount_cents, bank_amount_cents, delta_amount_cents,
                        currency, period_ym, rule_applied, notes
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        br.bridge_id,
                        br.status,
                        json.dumps(br.ledger_entry_ids),
                        json.dumps(br.bank_txn_ids),
                        decimal_to_cents(br.ledger_amount),
                        decimal_to_cents(br.bank_amount),
                        decimal_to_cents(br.delta_amount),
                        br.currency,
                        br.period_ym,
                        br.rule_applied,
                        br.notes,
                    ),
                )
            self._conn.commit()
            return len(bridges)

    def upsert_findings(self, findings: list[ControlFinding]) -> int:
        with self._lock:
            for f in findings:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO fact_spend_audit_findings (
                        finding_id, rule_id, severity, category, entity_id,
                        vendor_key, department_name, period_ym, amount_cents,
                        currency, potential_recovery_cents, is_sentinel, detail
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f.finding_id,
                        f.rule_id,
                        f.severity,
                        f.category,
                        f.entity_id,
                        f.vendor_key,
                        f.department_name,
                        f.period_ym,
                        decimal_to_cents(f.amount),
                        f.currency,
                        decimal_to_cents(f.potential_recovery),
                        1 if f.is_sentinel else 0,
                        f.detail,
                    ),
                )
            self._conn.commit()
            return len(findings)

    def upsert_quarantine(self, rows: list[QuarantineRow]) -> int:
        with self._lock:
            for q in rows:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO quarantine_records (
                        quarantine_id, source_file, source_format, row_number,
                        reason_code, reason_detail, raw_payload_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        q.quarantine_id,
                        q.source_file,
                        q.source_format,
                        q.row_number,
                        q.reason_code,
                        q.reason_detail,
                        q.raw_payload_json,
                    ),
                )
            self._conn.commit()
            return len(rows)

    def close_period(self, period_ym: str, *, closed_by: str = "controller") -> PeriodCloseRecord:
        """Seal an accounting month with SHA-256 fingerprint (D56)."""
        clean_closed_by = closed_by.strip()
        if not clean_closed_by:
            raise err_invalid_payload(
                "El campo 'closed_by' no puede estar vacio ni contener solo espacios.",
                http_status=422,
            )
        with self._lock:
            if self.is_period_closed(period_ym):
                raise err_post_close_mutation(period_ym, f"close_period:{period_ym}")
            ledger_rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM fact_ledger_entries WHERE period_ym = ?", (period_ym,)
                ).fetchall()
            ]
            bank_rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM fact_bank_movements WHERE period_ym = ?", (period_ym,)
                ).fetchall()
            ]
            if not ledger_rows and not bank_rows:
                raise err_not_found(
                    f"period:{period_ym}",
                    hint="Solo se pueden cerrar periodos con asientos o movimientos cargados.",
                )
            rec = build_period_close_record(
                period_ym, ledger_rows, bank_rows, closed_by=clean_closed_by
            )
            self._conn.execute(
                """
                INSERT INTO period_closes (
                    period_ym, status, closed_by, closed_at, ledger_count, bank_count,
                    total_inflows_cents, total_outflows_cents, net_cash_cents, fingerprint_sha256
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.period_ym,
                    rec.status,
                    rec.closed_by,
                    rec.closed_at,
                    rec.ledger_count,
                    rec.bank_count,
                    decimal_to_cents(rec.total_inflows),
                    decimal_to_cents(rec.total_outflows),
                    decimal_to_cents(rec.net_cash),
                    rec.fingerprint_sha256,
                ),
            )
            self._conn.commit()
            return rec

    def verify_period_close_integrity(self, period_ym: str) -> dict[str, Any]:
        """Recompute SHA-256 fingerprint for a closed period and verify zero tampering."""
        with self._lock:
            stored = self._conn.execute(
                "SELECT * FROM period_closes WHERE period_ym = ?", (period_ym,)
            ).fetchone()
            if stored is None:
                raise err_not_found(f"period_close:{period_ym}")
            ledger_rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM fact_ledger_entries WHERE period_ym = ?", (period_ym,)
                ).fetchall()
            ]
            bank_rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM fact_bank_movements WHERE period_ym = ?", (period_ym,)
                ).fetchall()
            ]
            current_fp = compute_period_fingerprint(period_ym, ledger_rows, bank_rows)
            return {
                "period_ym": period_ym,
                "stored_fingerprint": stored["fingerprint_sha256"],
                "computed_fingerprint": current_fp,
                "integrity_valid": current_fp == stored["fingerprint_sha256"],
                "closed_by": stored["closed_by"],
                "closed_at": stored["closed_at"],
                "net_cash": str(cents_to_decimal(int(stored["net_cash_cents"]))),
            }

    def list_period_closes(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM period_closes ORDER BY period_ym"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_quarantine(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM quarantine_records ORDER BY source_file, row_number"
            ).fetchall()
            return [dict(r) for r in rows]

    def export_to_parquet(self, parquet_dir: Path | str) -> dict[str, Any]:
        """Export all Star Schema tables to Parquet and verify readability + row counts via DuckDB."""
        out_dir = Path(parquet_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        exported_counts: dict[str, int] = {}

        with self._lock:
            for table in STAR_EXPORT_TABLES:
                cur = self._conn.execute(f"SELECT * FROM {table}")
                col_names = [desc[0] for desc in cur.description]
                rows = cur.fetchall()
                if rows:
                    columns_data = {
                        col: [row[idx] for row in rows] for idx, col in enumerate(col_names)
                    }
                    arrow_table = pa.table(columns_data)
                else:
                    # Preserve column schema on empty audit tables (e.g. before first period close)
                    pragma = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
                    fields = []
                    for col_info in pragma:
                        cname = col_info["name"]
                        ctype = str(col_info["type"]).upper()
                        pa_type = pa.int64() if "INT" in ctype else pa.string()
                        fields.append(pa.field(cname, pa_type))
                    arrow_table = pa.Table.from_pylist([], schema=pa.schema(fields))

                pq.write_table(arrow_table, out_dir / f"{table}.parquet")
                exported_counts[table] = len(rows)

        # Verify every exported Parquet file directly with DuckDB
        duck_counts: dict[str, int] = {}
        con = duckdb.connect(":memory:")
        try:
            for table in STAR_EXPORT_TABLES:
                pq_file = (out_dir / f"{table}.parquet").as_posix()
                cnt = con.execute(f"SELECT COUNT(*) FROM read_parquet('{pq_file}')").fetchone()
                duck_counts[table] = int(cnt[0]) if cnt else 0
        finally:
            con.close()

        return {
            "parquet_dir": str(out_dir),
            "sqlite_counts": exported_counts,
            "duckdb_counts": duck_counts,
            "counts_match": exported_counts == duck_counts,
        }
