"""Lender name normalization and MERS detection."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

MERS_RE = re.compile(r"MORTGAGE\s+ELECTRONIC\s+REGISTRATION|^\s*M\.?\s*E\.?\s*R\.?\s*S\.?(\s|,|$|\s+INC)")

# Trailing legal-entity noise removed (repeatedly) from the end of a name.
_SUFFIXES = [
    "NATIONAL ASSOCIATION", "NATL ASSN", "NATL ASSOC", "N A", "NA",
    "FEDERAL SAVINGS BANK", "FSB", "F S B", "SSB",
    "LIMITED LIABILITY COMPANY", "LLC", "L L C", "INCORPORATED", "INC",
    "CORPORATION", "CORP", "COMPANY", "CO", "LIMITED", "LTD", "LP", "L P", "LLP", "PLLC",
]
_SUFFIX_RE = re.compile(r"(?:\s+(?:" + "|".join(re.escape(s) for s in _SUFFIXES) + r"))+$")
_TAIL_RE = re.compile(
    r"\b(ITS|THEIR|AND ITS)\s+SUCCESSORS?\b.*$|\bAS\s+(NOMINEE|TRUSTEE|AGENT)\b.*$|\bISAOA\b.*$|\bATIMA\b.*$"
)

ALIAS_FILE = Path(__file__).resolve().parent.parent / "data" / "aliases.json"


def _load_aliases() -> dict[str, list[tuple[re.Pattern, str]]]:
    try:
        raw = json.loads(ALIAS_FILE.read_text())
    except FileNotFoundError:
        return {}
    return {sec: [(re.compile(pat), name) for pat, name in m.items()]
            for sec, m in raw.items() if isinstance(m, dict)}


ALIASES = _load_aliases()


def is_mers(name: str | None) -> bool:
    return bool(name) and bool(MERS_RE.search(name.upper()))


def normalize_key(name: str) -> str:
    """Collapse variants like 'JPMORGAN CHASE BANK, N.A.' and 'JPMORGAN CHASE BANK NA'."""
    s = name.upper().replace("&", " AND ")
    s = re.split(r"\b(?:D/B/A|DBA|F/K/A|FKA|A/K/A|AKA)\b", s)[0]
    s = re.sub(r"[.,'\"`]", " ", s)
    s = re.sub(r"[^A-Z0-9/\- ]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _TAIL_RE.sub("", s).strip()
    s = re.sub(r"^THE\s+", "", s)
    s = _SUFFIX_RE.sub("", s).strip(" -/")
    return s


def alias(name: str, section: str = "lenders") -> str | None:
    key = normalize_key(name)
    for pat, display in ALIASES.get(section, []):
        if pat.search(key):
            return display
    return None


def canonical(name: str, section: str = "lenders") -> tuple[str, str | None]:
    """Return (key, alias display name or None)."""
    key = normalize_key(name)
    for pat, display in ALIASES.get(section, []):
        if pat.search(key):
            return display.upper(), display
    return key, None


def display_names(raw_by_key: dict[str, list[str]]) -> dict[str, str]:
    """Pick a display name per key: alias if any, else the most common raw spelling."""
    out = {}
    for key, raws in raw_by_key.items():
        _, alias = canonical(raws[0])
        out[key] = alias or Counter(raws).most_common(1)[0][0]
    return out
