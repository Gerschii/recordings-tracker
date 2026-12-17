"""Lender name normalization and MERS detection."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

MERS_RE = re.compile(r"MORTGAGE\s+ELECTRONIC\s+RE|^\s*M\.?\s*E\.?\s*R\.?\s*S\.?(\s|,|$|\s+INC)")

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


DBA_RE = re.compile(r"\b(?:D/B/A|DBA|DOING\s+BUSINESS\s+AS)\b[\s.:,]*", re.I)
_SMALL = {"OF", "AND", "THE", "FOR", "AT"}


def dba_brand(name: str | None) -> str | None:
    """The trade name after d/b/a ('CMG MORTGAGE, INC. DBA CMG HOME LOANS' -> 'CMG HOME LOANS')."""
    if not name:
        return None
    parts = DBA_RE.split(name, maxsplit=1)
    if len(parts) < 2:
        return None
    brand = re.split(r"\b(?:F/K/A|FKA|A/K/A|AKA)\b", parts[1], flags=re.I)[0]
    brand = _TAIL_RE.sub("", brand.upper()).strip(" ,.;:-")
    return brand or None


_TITLE_WORDS = {"INC", "LTD", "CO", "ONE", "NEW", "BAY", "SUN", "KEY", "OAK", "ARC", "ICE", "AIM"}


def pretty_person(name: str) -> str:
    """Tidy an OCR'd person name: drop stray marks and trailing OCR noise, fix all-caps."""
    s = re.sub(r"[\[\]{}|_\"]", " ", name)
    s = re.sub(r"\b([A-Za-z]{2,})\.\s", r"\1 ", s)          # "Sean. Charles" -> "Sean Charles"
    s = s.replace(",", " ")
    out = []
    for i, w in enumerate(s.split()):
        if i >= 2 and (w[0].islower() or not re.search(r"[A-Za-z]", w)) and w.lower() not in ("de", "la", "van", "von", "del", "da"):
            break                                            # "Joseph Palermo ee staw York County"
        if i >= 2 and w.upper() in ("REG", "NMLS", "ID", "COUNTY", "LICENSE", "LIC"):
            break
        out.append(w)
    s = " ".join(out).strip(" .-")
    if s == s.upper() or s == s.lower():
        s = " ".join(p[:1].upper() + p[1:].lower() if len(p) > 1 else p.upper() for p in s.split())
    return s


def pretty(name: str) -> str:
    """Title-case an all-caps trade name, keeping short acronyms (CMG, RBC, U.S.)."""
    if name != name.upper():
        return name.rstrip(" ,;")
    words = []
    for i, w in enumerate(name.split()):
        letters = re.sub(r"[^A-Z]", "", w)
        if w in _SMALL and i:
            words.append(w.lower())
        elif letters in _TITLE_WORDS:
            words.append(w.capitalize())
        elif len(letters) <= 3 and w not in _SMALL:
            words.append(w)
        else:
            words.append(w.capitalize())
    return " ".join(words).rstrip(" ,;")


def is_mers(name: str | None) -> bool:
    return bool(name) and bool(MERS_RE.search(name.upper()))


def normalize_key(name: str) -> str:
    """Collapse variants like 'JPMORGAN CHASE BANK, N.A.' and 'JPMORGAN CHASE BANK NA'."""
    s = name.upper().replace("&", " AND ")
    parts = re.split(r"\b(?:D/B/A|DBA|F/K/A|FKA|A/K/A|AKA)\b", s)
    s = parts[0] if parts[0].strip(" ,.") or len(parts) == 1 else parts[1]
    s = re.sub(r"[.,'\"`]", " ", s)
    s = re.sub(r"[^A-Z0-9/\- ]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _TAIL_RE.sub("", s).strip()
    s = re.sub(r"^THE\s+", "", s)
    s = _SUFFIX_RE.sub("", s).strip(" -/")
    return s


def alias(name: str, section: str = "lenders") -> str | None:
    """Display name from data/aliases.json; a d/b/a brand wins over the legal name."""
    brand = dba_brand(name)
    for cand in ([brand] if brand else []) + [name]:
        key = normalize_key(cand)
        for pat, display in ALIASES.get(section, []):
            if pat.search(key):
                return display
    return pretty(brand) if brand else None


def canonical(name: str, section: str = "lenders") -> tuple[str, str | None]:
    """Return (key, alias display name or None)."""
    display = alias(name, section)
    if display:
        return display.upper(), display
    return normalize_key(name), None


def display_names(raw_by_key: dict[str, list[str]]) -> dict[str, str]:
    """Pick a display name per key: alias if any, else the most common raw spelling."""
    out = {}
    for key, raws in raw_by_key.items():
        _, alias = canonical(raws[0])
        out[key] = alias or Counter(raws).most_common(1)[0][0]
    return out
