"""Fetch real public municipal payment datasets (Chicago 7,876 sample + live Socrata s4vu-giwb).

All sources are public domain / MIT with zero API keys required.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT_DIR / "data" / "cache"
FIXTURES_DIR = ROOT_DIR / "tests" / "fixtures"

CHICAGO_SAMPLE_URL = (
    "https://raw.githubusercontent.com/Helios337/FinFlow/master/data/sample/chicago_payments_sample.csv"
)
CHICAGO_SOCRATA_URL = "https://data.cityofchicago.org/resource/s4vu-giwb.json?$limit=50"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch_all(*, write_fixtures: bool = False, timeout: int = 30) -> dict[str, Any]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Fetch 7,876 real Chicago municipal payments sample
    print(f"Descargando chicago_payments_sample.csv desde {CHICAGO_SAMPLE_URL} ...")
    resp_csv = requests.get(CHICAGO_SAMPLE_URL, timeout=timeout)
    resp_csv.raise_for_status()
    csv_bytes = resp_csv.content
    csv_path = CACHE_DIR / "chicago_payments_sample.csv"
    csv_path.write_bytes(csv_bytes)

    csv_text = csv_bytes.decode("utf-8-sig")
    csv_rows = list(csv.DictReader(io.StringIO(csv_text)))
    print(f"  -> {len(csv_rows)} filas descargadas ({len(csv_bytes):,} bytes).")

    # 2. Fetch 50 live raw rows from City of Chicago Socrata s4vu-giwb API
    print(f"Descargando muestra en vivo Socrata s4vu-giwb desde {CHICAGO_SOCRATA_URL} ...")
    resp_soc = requests.get(CHICAGO_SOCRATA_URL, timeout=timeout)
    resp_soc.raise_for_status()
    socrata_rows = resp_soc.json()
    if not isinstance(socrata_rows, list):
        raise RuntimeError("Respuesta Socrata inesperada (se esperaba lista JSON).")
    soc_bytes = json.dumps(socrata_rows, indent=2, ensure_ascii=False).encode("utf-8")
    soc_path = CACHE_DIR / "chicago_socrata_live_50.json"
    soc_path.write_bytes(soc_bytes)
    print(f"  -> {len(socrata_rows)} filas descargadas ({len(soc_bytes):,} bytes).")

    # Optional: build compact offline real fixtures for network-free pytest runs
    if write_fixtures:
        # Select a representative slice of 260 real rows preserving duplicates, negatives, missing depts, statutory
        sample_subset = _select_representative_chicago_subset(csv_rows, target=260)
        fx_csv = FIXTURES_DIR / "chicago_sample_offline.csv"
        fieldnames = list(csv_rows[0].keys())
        with fx_csv.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(sample_subset)

        # Keep 20 real Socrata rows guaranteeing any truncated dates (e.g. '2009') are included
        truncated = [r for r in socrata_rows if len(str(r.get("check_date", ""))) <= 6]
        others = [r for r in socrata_rows if r not in truncated]
        soc_subset = (truncated + others)[:20]
        fx_soc = FIXTURES_DIR / "chicago_socrata_live_20.json"
        fx_soc.write_text(json.dumps(soc_subset, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            f"  -> Fixtures offline guardados: {fx_csv.name} ({len(sample_subset)} filas), "
            f"{fx_soc.name} ({len(soc_subset)} filas, {len(truncated)} con fecha truncada real)."
        )

    manifest = {
        "fetched_at_utc": datetime.now(UTC).isoformat(),
        "datasets": [
            {
                "name": "chicago_payments_sample.csv",
                "source_url": CHICAGO_SAMPLE_URL,
                "license": "Public Domain (City of Chicago) / MIT sample",
                "rows": len(csv_rows),
                "bytes": len(csv_bytes),
                "sha256": _sha256(csv_bytes),
            },
            {
                "name": "chicago_socrata_live_50.json",
                "source_url": CHICAGO_SOCRATA_URL,
                "license": "Public Domain (City of Chicago Data Portal, dataset s4vu-giwb)",
                "rows": len(socrata_rows),
                "bytes": len(soc_bytes),
                "sha256": _sha256(soc_bytes),
            },
        ],
    }
    (CACHE_DIR / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"Manifest guardado en {CACHE_DIR / 'manifest.json'}")
    return manifest


def _select_representative_chicago_subset(
    rows: list[dict[str, str]], target: int = 260
) -> list[dict[str, str]]:
    """Select real rows preserving negatives, missing depts, statutory funds, and duplicate groups."""
    selected: list[dict[str, str]] = []
    seen_ids: set[str] = set()

    def _add(row: dict[str, str]) -> None:
        pid = row.get("payment_id", "") or json.dumps(row, sort_keys=True)
        if pid not in seen_ids:
            seen_ids.add(pid)
            selected.append(row)

    # Include any real sentinel row (>= 99,999,999 USD)
    for r in rows:
        raw_amt = r.get("amount", "").strip().lstrip("-")
        if raw_amt.replace(".", "", 1).isdigit() and float(raw_amt) >= 99_999_999.0:
            _add(r)

    # Include negative reversals
    for r in rows:
        if r.get("amount", "").strip().startswith("-"):
            _add(r)
            if len(selected) >= 25:
                break

    # Include statutory annuity/pension/treasurer/secretary of state rows
    for r in rows:
        v = r.get("vendor_name", "").upper()
        if any(
            kw in v
            for kw in (
                "ANNUITY",
                "PENSION",
                "RETIREMENT",
                "WELFARE FUND",
                "COUNTY TREASURER",
                "SECRETARY OF STATE",
            )
        ):
            _add(r)
            if len(selected) >= 55:
                break

    # Include exact same-day same-vendor-amount groups
    buckets: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    for r in rows:
        key = (r.get("vendor_name", ""), r.get("amount", ""), r.get("check_date", ""))
        buckets.setdefault(key, []).append(r)
    for grp in buckets.values():
        vouchers = {x.get("voucher_number", "") for x in grp}
        if len(vouchers) >= 2:
            for item in grp[:4]:
                _add(item)
            if len(selected) >= 120:
                break

    # Fill remainder with sequential real rows (contains missing departments, normal vendors, etc.)
    for r in rows:
        if len(selected) >= target:
            break
        _add(r)

    return selected


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch real Chicago public payment datasets.")
    parser.add_argument(
        "--write-fixtures",
        action="store_true",
        help="Also refresh compact offline fixtures in tests/fixtures/.",
    )
    args = parser.parse_args()
    fetch_all(write_fixtures=args.write_fixtures)


if __name__ == "__main__":
    main()
