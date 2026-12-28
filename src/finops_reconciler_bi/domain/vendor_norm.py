"""Canonical vendor normalization (Spanish + international suffixes) and parent-group aliases."""

from __future__ import annotations

import re
import unicodedata

# Ordered longest-first so multi-token Spanish/international forms strip cleanly.
_LEGAL_SUFFIX_TOKENS: tuple[tuple[str, ...], ...] = (
    ("SOCIEDAD", "LIMITADA", "UNIPERSONAL"),
    ("SOCIEDAD", "ANONIMA", "UNIPERSONAL"),
    ("SOCIEDAD", "LIMITADA", "PROFESIONAL"),
    ("SOCIEDAD", "LIMITADA"),
    ("SOCIEDAD", "ANONIMA"),
    ("S", "L", "N", "E"),
    ("S", "A", "R", "L"),
    ("S", "L", "U"),
    ("S", "A", "U"),
    ("S", "L", "P"),
    ("S", "R", "L"),
    ("S", "COOP"),
    ("S", "L"),
    ("S", "A"),
    ("S", "C"),
    ("L", "L", "C"),
    ("L", "L", "P"),
    ("B", "V"),
    ("N", "V"),
    ("SLNE",),
    ("SARL",),
    ("SLU",),
    ("SAU",),
    ("SLP",),
    ("SRL",),
    ("SCOOP",),
    ("SL",),
    ("SA",),
    ("GMBH",),
    ("LLC",),
    ("LLP",),
    ("INC",),
    ("INCORPORATED",),
    ("CORP",),
    ("CORPORATION",),
    ("LTD",),
    ("LIMITED",),
    ("PLC",),
    ("BV",),
    ("NV",),
    ("CO",),
    ("COMPANY",),
    ("LP",),
)

# Default bank-descriptor / subsidiary -> canonical parent vendor group map.
# Keys are normalized prefixes or full vendor_keys.
DEFAULT_VENDOR_ALIASES: dict[str, str] = {
    "AMZN MKTP": "AMAZON EU",
    "AMZN": "AMAZON EU",
    "AMAZON EU": "AMAZON EU",
    "AMAZON WEB SERVICES": "AMAZON EU",
    "AWS EMEA": "AMAZON EU",
    "MOVISTAR": "TELEFONICA DE ESPANA",
    "TELEFONICA MOVILES": "TELEFONICA DE ESPANA",
    "TELEFONICA DE ESPANA": "TELEFONICA DE ESPANA",
    "ENDESA ENERGIA": "ENDESA ENERGIA",
    "ENDESA X": "ENDESA ENERGIA",
    "IBERDROLA CLIENTES": "IBERDROLA CLIENTES",
    "IBERDROLA": "IBERDROLA CLIENTES",
    "GOOGLE CLOUD": "GOOGLE IRELAND",
    "GOOGLE IRELAND": "GOOGLE IRELAND",
    "MSFT": "MICROSOFT IRELAND",
    "MICROSOFT IRELAND": "MICROSOFT IRELAND",
    "STRIPE PAYMENTS": "STRIPE PAYMENTS EUROPE",
    "STRIPE": "STRIPE PAYMENTS EUROPE",
    "CORREOS EXPRESS": "CORREOS",
    "SOCIEDAD ESTATAL CORREOS": "CORREOS",
    "RENFE VIAJEROS": "RENFE",
    "RENFE": "RENFE",
    "SUMINISTROS IBERICOS": "SUMINISTROS IBERICOS",
    "LOGISTICA NORTE": "LOGISTICA NORTE",
}

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_vendor_key(raw: str | None) -> str:
    """Normalize a vendor/counterparty string into a canonical accent-free key without legal suffixes."""
    if not raw or not raw.strip():
        return "UNKNOWN"
    cleaned = strip_accents(raw).upper()
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return "UNKNOWN"

    tokens = cleaned.split()
    changed = True
    while changed and len(tokens) > 1:
        changed = False
        for suffix in _LEGAL_SUFFIX_TOKENS:
            n = len(suffix)
            if len(tokens) > n and tuple(tokens[-n:]) == suffix:
                tokens = tokens[:-n]
                changed = True
                break

    return " ".join(tokens) if tokens else "UNKNOWN"


def resolve_vendor_group(
    raw: str | None,
    alias_map: dict[str, str] | None = None,
) -> tuple[str, str, bool]:
    """Return (vendor_key, parent_group, alias_matched) for bank descriptors & ERP vendor names."""
    key = normalize_vendor_key(raw)
    if key == "UNKNOWN":
        return ("UNKNOWN", "UNKNOWN", False)

    merged = dict(DEFAULT_VENDOR_ALIASES)
    if alias_map:
        for k, v in alias_map.items():
            merged[normalize_vendor_key(k)] = normalize_vendor_key(v)

    if key in merged:
        target = merged[key]
        return (key, target, target != key)

    # Longest-prefix matching for noisy card/bank descriptors (e.g. 'AMZN MKTP ES 84K92L')
    best_prefix = ""
    best_target = ""
    for prefix, target in merged.items():
        if (key == prefix or key.startswith(prefix + " ")) and len(prefix) > len(best_prefix):
            best_prefix = prefix
            best_target = target

    if best_target:
        return (key, best_target, True)

    return (key, key, False)


def vendor_similarity_match(
    vendor_a: str | None,
    vendor_b: str | None,
    alias_map: dict[str, str] | None = None,
) -> tuple[bool, bool]:
    """Return (matched, via_alias) comparing two counterparty strings canonically."""
    key_a, grp_a, alias_a = resolve_vendor_group(vendor_a, alias_map)
    key_b, grp_b, alias_b = resolve_vendor_group(vendor_b, alias_map)
    if key_a == "UNKNOWN" or key_b == "UNKNOWN":
        return (False, False)
    if key_a == key_b:
        return (True, False)
    if grp_a == grp_b:
        return (True, True)
    # Token-containment check when one descriptor is a clear prefix of the other (min 2 tokens or 6 chars)
    if len(key_a) >= 6 and (key_b.startswith(key_a + " ") or key_a.startswith(key_b + " ")):
        return (True, alias_a or alias_b or True)
    return (False, False)
