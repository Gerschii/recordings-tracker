#!/usr/bin/env python3
"""Merge phase-2 extractions into transactions and resolve canonical lender / broker / LO names.

Canonical name, in order of preference:
  1. data/nmls/<id>.json official_name (manual NMLS Consumer Access lookups)
  2. data/aliases.json display name for the section (lenders / brokers / loan_officers)
  3. the name most often extracted with that NMLS ID
  4. for names with no NMLS ID: alias, else the most common spelling of the normalized name

Names without an NMLS ID join an NMLS entity when the same normalized name appears with that
ID elsewhere, so the ACRIS party "JPMORGAN CHASE BANK, N.A." and an extracted
"JPMorgan Chase Bank NA" (NMLS 399798) land on the same leaderboard row.

    python scripts/entities.py --missing     # NMLS IDs with no cache file, busiest first
"""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from collections import Counter, defaultdict
from pathlib import Path

import lenders
import rules

ROOT = Path(__file__).resolve().parent.parent
NMLS_DIR = ROOT / "data" / "nmls"
LIEN_TYPES = ("MTGE", "AGMT")
ROLES = {  # role -> (extraction name field, nmls field, aliases section, person?)
    "lender": ("lender_name", "lender_nmls", "lenders", False),
    "broker": ("broker_name", "broker_nmls", "brokers", False),
    "lo": ("loan_officer_name", "loan_officer_nmls", "loan_officers", True),
}


def load_nmls() -> dict[str, dict]:
    return rules.load_nmls()


def person_key(name: str) -> str:
    s = re.sub(r"[^A-Z ]", " ", name.upper())
    s = re.sub(r"\b(MR|MRS|MS|DR|JR|SR|II|III|NMLS|ID)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def name_key(name: str, person: bool) -> str:
    return person_key(name) if person else lenders.normalize_key(name)


def names_match(a: str, b: str, person: bool) -> bool:
    ka, kb = name_key(a, person), name_key(b, person)
    if not ka or not kb:
        return True
    if ka == kb or ka.startswith(kb) or kb.startswith(ka):
        return True
    if not person and lenders.alias(a) and lenders.alias(a) == lenders.alias(b):
        return True
    if person:  # same first and last name; middle names / initials ignored
        pa, pb = ka.split(), kb.split()
        return len(pa) >= 2 and len(pb) >= 2 and pa[0] == pb[0] and pa[-1] == pb[-1]
    ta, tb = set(ka.split()), set(kb.split())
    return len(ta & tb) / len(ta | tb) >= 0.6


def merged_extraction(t: dict, extractions: dict) -> tuple[dict | None, dict | None]:
    """Field-wise merge over the transaction's MTGE/AGMT docs, primary document first."""
    docs = sorted((d for d in t["documents"] if d["doc_type"] in LIEN_TYPES),
                  key=lambda d: d["document_id"] != t["document_id"])
    recs = [extractions[d["document_id"]] for d in docs if d["document_id"] in extractions]
    if not recs:
        return None, None
    ok = [r for r in recs if r.get("result")]
    if not ok:
        return None, recs[0]
    out = dict(ok[0]["result"])
    for r in ok[1:]:
        for k, v in r["result"].items():
            if out.get(k) in (None, [], "") and v not in (None, [], ""):
                out[k] = v
    return out, ok[0]


def resolve(txns: list[dict], extractions: dict, nmls_cache: dict | None = None):
    nmls_cache = load_nmls() if nmls_cache is None else nmls_cache
    ex_by_txn = {}
    for t in txns:
        t.pop("ocr", None)
        ex, rec = merged_extraction(t, extractions)
        ex_by_txn[t["document_id"]] = ex
        status = rec.get("status") if rec else None
        t["extract_status"] = (None if rec is None else "done" if status == "done"
                               else "pending" if status == "claude_pending" else "review")
        t["extract_method"] = rec.get("method") if rec else None
        t["extract_confidence"] = ex.get("confidence") if ex else None
        t["extracted_at"] = rec.get("extracted_at") if rec else None
        t["loan_type_hint"] = ex.get("loan_type_hint") if ex else None
        # In a CEMA a rate read from the first pages may be an old loan's; only docfacts' consolidated-note rate counts.
        t["interest_rate"] = ex.get("interest_rate_if_shown") if ex and not t.get("is_cema") else None
        t["source_pages"] = ex.get("source_pages") if ex else None
        # Re-verify against the current NMLS cache, so a new data/nmls/ file takes effect without re-OCR.
        t["verification"] = {role: rules.verify(ex.get(nf), ex.get(idf), nmls_cache, person)
                             for role, (nf, idf, _, person) in ROLES.items()} if ex else None
        t["verified"] = bool(ex) and t["verification"]["lender"] == "verified"
        t["review"] = []
        if rec is not None:
            if status not in ("done", "claude_pending"):
                t["review"] += rec.get("why") or [f"status: {status}"]
            if ex and ex.get("confidence") == "low" and "low confidence" not in t["review"]:
                t["review"].append("low confidence")
            if ex and not ex.get("lender_name") and not t.get("lender_raw") \
                    and not any("lender not found" in w for w in t["review"]):  # no lender anywhere
                t["review"].append("lender missing from document")
            for role, v in (t["verification"] or {}).items():
                if v == "mismatch":
                    t["review"].append(f"{role} name doesn't match its NMLS record")

    for role, (nf, idf, section, person) in ROLES.items():
        # Observed (name, nmls) per transaction. Lender falls back to the ACRIS party name.
        obs = {}
        for t in txns:
            ex = ex_by_txn[t["document_id"]] or {}
            name, nmls, src = ex.get(nf), ex.get(idf), "document" if ex.get(nf) else None
            if person and name and re.search(r"(?i)\b(LENDING|MORTGAGE|LLC|BANK|INC|CAPITAL|FUNDING|CORP)\b", name):
                name, src = None, None                     # a company read where a person belongs
            if role == "lender" and t.get("lender_raw") and not lenders.is_mers(t["lender_raw"]) and name:
                # OCR cut the name short ("Ice" for ICE LENDER HOLDINGS LLC) or picked up junk
                # ("an individual or", "NY 10309"): use the lender named on the ACRIS record.
                kd, kr = lenders.normalize_key(name), lenders.normalize_key(t["lender_raw"])
                if (kr.startswith(kd) and len(kd) < len(kr)) or not re.match(r"[A-Z0-9&]", name) \
                        or re.match(r"(?i)^(NY|NEW YORK)\s+\d", name) or len(kd) < 3:
                    name, src = t["lender_raw"], "acris_party"
            if role == "lender" and not name and t.get("lender_raw"):
                name, src = t["lender_raw"], "acris_party"
            obs[t["document_id"]] = (name, nmls, src)

        names_by_id: dict[str, Counter] = defaultdict(Counter)
        id_votes: dict[str, Counter] = defaultdict(Counter)
        for name, nmls, _ in obs.values():
            if name and nmls:
                names_by_id[nmls][name] += 1
                id_votes[name_key(name, person)][nmls] += 1
        raw_by_key: dict[str, Counter] = defaultdict(Counter)

        def entity(name, nmls):
            if nmls:
                return f"nmls:{nmls}"
            k = name_key(name, person)
            if k in id_votes:
                return f"nmls:{id_votes[k].most_common(1)[0][0]}"
            a = lenders.alias(name, section)
            return f"alias:{a.upper()}" if a else f"name:{k}"

        keys = {}
        for tid, (name, nmls, _) in obs.items():
            if name or nmls:
                keys[tid] = entity(name, nmls)
                if name:
                    raw_by_key[keys[tid]][name] += 1

        # Merge near-identical spellings left by OCR ("Scott Mantel" / "Scott Nantel",
        # "Tikva Hope Sekezi" / "Tikva Hope ekezi") into the most common one.
        size = {k: sum(v.values()) for k, v in raw_by_key.items()}
        order = sorted(raw_by_key, key=lambda k: (not k.startswith("nmls:"), -size[k], k))
        norm = {k: name_key(raw_by_key[k].most_common(1)[0][0], person) for k in order}
        into = {}
        for i, k in enumerate(order):
            if not norm[k]:
                continue
            for k2 in order[:i]:
                if k2 in into or not norm[k2]:
                    continue
                a, b = norm[k], norm[k2]
                same_start = a.split()[0][:1] == b.split()[0][:1]
                wa, wb = a.split(), b.split()
                prefix = person and len(wa) >= 2 and len(wb) >= 2 and (wa == wb[:len(wa)] or wb == wa[:len(wb)])
                if prefix or (same_start and SequenceMatcher(None, a, b).ratio() >= (0.88 if person else 0.9)):
                    into[k] = k2
                    break
        for k, k2 in into.items():
            raw_by_key[k2].update(raw_by_key.pop(k))
        keys = {tid: into.get(k, k) for tid, k in keys.items()}

        display = {}
        for key, raws in raw_by_key.items():
            top = raws.most_common(1)[0][0]
            nid = key[5:] if key.startswith("nmls:") else None
            official = (nmls_cache.get(nid) or {}).get("official_name") if nid else None
            display[key] = official or lenders.alias(top, section) or (
                lenders.pretty_person(top) if person else lenders.pretty(top))
        for key in keys.values():
            # An NMLS number with no name read anywhere shows as blank, not as "NMLS 12345".
            display.setdefault(key, None if key.startswith("nmls:") else key)

        for t in txns:
            name, nmls, src = obs[t["document_id"]]
            key = keys.get(t["document_id"])
            t[f"{role}_key"] = key
            t[role] = display.get(key) if key else None
            t[f"{role}_name"] = name if src == "document" else None
            t[f"{role}_nmls"] = nmls
            if role == "lender":
                t["lender_source"] = src
            if name and nmls and src == "document" and not (nmls_cache.get(nmls) or {}).get("official_name"):
                # No NMLS record yet: flag names that disagree with what other documents show for the ID.
                expected = names_by_id[nmls].most_common(1)[0][0]
                if not names_match(name, expected, person):
                    t["review"].append(f"{role} name/NMLS mismatch: '{name}' vs NMLS {nmls} '{expected}' on other documents")

    for t in txns:  # broker only when it differs from the lender
        if t.get("broker_key") and (t["broker_key"] == t.get("lender_key")
                                    or (t.get("broker") and t.get("lender")
                                        and names_match(t["broker"], t["lender"], False))):
            for k in ("broker", "broker_key", "broker_name", "broker_nmls"):
                t[k] = None


def missing_nmls(txns) -> list[tuple[str, str, int]]:
    cache = load_nmls()
    c = Counter()
    label = {}
    for t in txns:
        for role in ROLES:
            nid = t.get(f"{role}_nmls")
            if nid and nid not in cache:
                c[nid] += 1
                label[nid] = (role, t.get(role))
    return [(nid, *label[nid], n) for nid, n in c.most_common()]


if __name__ == "__main__":
    import sys
    if "--missing" in sys.argv:
        data = json.loads((ROOT / "data" / "transactions.json").read_text())["transactions"]
        for nid, role, name, n in missing_nmls(data):
            kind = "INDIVIDUAL" if role == "lo" else "COMPANY"
            print(f"{nid:>10}  {n:>4}  {role:6} {name}   "
                  f"https://www.nmlsconsumeraccess.org/EntityDetails.aspx/{kind}/{nid}")
