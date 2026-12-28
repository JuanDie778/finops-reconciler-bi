"""Typed application configuration with exact Decimal thresholds and safe defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from finops_reconciler_bi.domain.money import to_decimal
from finops_reconciler_bi.errors import normalize_docs_base_url


def _env_decimal(name: str, default: str) -> Decimal:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return to_decimal(default)
    return to_decimal(raw.strip())


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


@dataclass
class AppConfig:
    env: str = field(default_factory=lambda: os.getenv("FOP_ENV", "dev").strip().lower() or "dev")
    api_key: str = field(default_factory=lambda: os.getenv("FOP_API_KEY", "").strip())
    db_path: Path = field(
        default_factory=lambda: Path(os.getenv("FOP_DB_PATH", "outputs/finops_star.sqlite"))
    )
    parquet_dir: Path = field(
        default_factory=lambda: Path(os.getenv("FOP_PARQUET_DIR", "outputs/star_parquet"))
    )
    local_timezone: str = field(
        default_factory=lambda: os.getenv("FOP_LOCAL_TIMEZONE", "Europe/Madrid").strip()
        or "Europe/Madrid"
    )
    po_tolerance_pct: Decimal = field(
        default_factory=lambda: _env_decimal("FOP_PO_TOLERANCE_PCT", "0.001")
    )
    recon_tolerance_pct: Decimal = field(
        default_factory=lambda: _env_decimal("FOP_RECON_TOLERANCE_PCT", "0.005")
    )
    recon_tolerance_min: Decimal = field(
        default_factory=lambda: _env_decimal("FOP_RECON_TOLERANCE_MIN", "0.01")
    )
    transfer_window_days: int = field(
        default_factory=lambda: _env_int("FOP_TRANSFER_WINDOW_DAYS", 2)
    )
    recon_window_days: int = field(default_factory=lambda: _env_int("FOP_RECON_WINDOW_DAYS", 5))
    docs_base_url: str | None = field(default=None)

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)
        self.parquet_dir = Path(self.parquet_dir)
        self.po_tolerance_pct = to_decimal(self.po_tolerance_pct)
        self.recon_tolerance_pct = to_decimal(self.recon_tolerance_pct)
        self.recon_tolerance_min = to_decimal(self.recon_tolerance_min)
        if self.docs_base_url is None:
            self.docs_base_url = normalize_docs_base_url(os.getenv("FOP_DOCS_BASE_URL"))
        else:
            self.docs_base_url = normalize_docs_base_url(self.docs_base_url)

    @property
    def is_prod(self) -> bool:
        return self.env == "prod"

    @property
    def zoneinfo(self) -> ZoneInfo:
        return ZoneInfo(self.local_timezone)
