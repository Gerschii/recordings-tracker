"""Mortgages from counties with no open data feed (Staten Island, Ocean County NJ).

A person drops the recorded mortgage PDFs into a county subfolder of the Drive folder;
scripts/drive_sync.py unpacks them into data/images/<prefix>-<name>/. This script reads each
one with the same free OCR + rules as Brooklyn, plus the facts Brooklyn gets from ACRIS
(borrower, amount, property address, dates), which here come from the document itself.

    python scripts/county.py           # read new county PDFs (this job's share)  -> data/county_extractions/
    python scripts/county.py --build   # all county results -> data/county.json (read by the site)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import extract  # noqa: E402
import images  # noqa: E402
import lenders  # noqa: E402
import ocr  # noqa: E402
import rules  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "county_extractions"
BUILD = ROOT / "data" / "county.json"
COUNTIES = {"si": "Staten Island", "oc": "Ocean County, NJ"}
VERSION = 2

MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
DATE_WORDS = re.compile(rf"(?i)\b({MONTHS})\s+(\d{{1,2}})\s*,?\s*(\d{{4}})")
BORROWER = [
    re.compile(r'(?i)["“”]?Borrower["“”]?\s*is\s+(.{3,200}?)\s*(?:,?\s*currently residing|,?\s*whose address|\.\s*Borrower is the mortgagor)'),
    re.compile(r'(?i)["“”]Borrower\.?["“”]\s*(.{3,200}?)\s*will\s*be\s*ca\w*ed'),
]
AMOUNT = re.compile(r"(?i)U\.?\s?S\.?\s?\$\s?([\d,]{4,}(?:\.\d{2})?)")
PROP_ADDR = [
    re.compile(r'(?i)Property\s+which\s+is\s+located\s+at\s+(.{5,160}?\b\d{5})(?:-\d{4})?\b'),
    re.compile(r'(?i)has\s+the\s+address\s+of\s+(.{5,160}?)\s*\(?["“”]?Property\s+Address'),
    re.compile(r'(?i)Property\s+Address\s*[:\-]\s*(.{5,120}?\b\d{5})\b'),
]
NOTE_DATE = re.compile(rf"(?i)(?:Security Instrument|Note|document)[^.]{{0,40}}?dated\s+((?:{MONTHS})\s+\d{{1,2}}\s*,?\s*\d{{4}})")
RECORDED = re.compile(rf"(?i)record(?:ed|ing)\s*(?:on|date)?\s*[:\-]?\s*(\d{{1,2}}/\d{{1,2}}/\d{{4}}|(?:{MONTHS})\s+\d{{1,2}}\s*,?\s*\d{{4}})")


def _iso(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        mo, d, y = map(int, m.groups())
    else:
        m = DATE_WORDS.search(s)
        if not m:
            return None
        mo = [x.lower() for x in MONTHS.split("|")].index(m.group(1).lower()) + 1
        d, y = int(m.group(2)), int(m.group(3))
    try:
        return datetime(y, mo, d).date().isoformat()
    except ValueError:
        return None


def facts(text: str) -> dict:
    flat = re.sub(r"\s+", " ", text.replace("“", '"').replace("”", '"'))
    out = {"borrower": None, "loan_amount": None, "address": None, "closing_date": None, "recorded_date": None}
    for pat in BORROWER:
        m = pat.search(flat)
        if m:
            b = re.split(r"(?i),?\s*(?:whose address|currently residing|residing at)", m.group(1))[0]
            out["borrower"] = re.sub(r"\s*[*,;]+\s*$", "", b).strip()
            break
    amounts = [float(a.replace(",", "")) for a in AMOUNT.findall(flat)]
    amounts = [a for a in amounts if 1000 <= a <= 100_000_000]
    out["loan_amount"] = amounts[0] if amounts else None
    for pat in PROP_ADDR:
        m = pat.search(flat)
        if m:
            a = re.sub(r"[\[{(][^\]})]{0,30}[\]})]", " ", m.group(1))   # form labels like [Street]
            out["address"] = re.sub(r"\s+,", ",", re.sub(r"\s+", " ", a)).strip(' ,."')
            break
    m = NOTE_DATE.search(flat)
    out["closing_date"] = _iso(m.group(1)) if m else None
    m = RECORDED.search(flat)
    out["recorded_date"] = _iso(m.group(1)) if m else None
    return out


def page_texts(source, doc_id: str, pages: list[int]) -> str:
    return "\n".join(ocr.ocr_page(source, doc_id, p)[0].text for p in pages)


def read_one(source, doc_id: str, cache: dict, known: dict) -> dict:
    prefix = doc_id.split("-", 1)[0]
    rec, _, _ = extract.ocr_and_rules(source, {"document_id": doc_id, "doc_type": "MTGE", "recorded_date": None},
                                      cache, known)
    total = rec["ocr"]["pages_total"]
    first = [p for p in (1, 2, 3, 4) if p <= total]  # parties, amount, dates
    found = facts(page_texts(source, doc_id, sorted(set(first) | set(rec["ocr"]["pages_ocred"]))))
    if not found["address"] and total > 4:  # the property paragraph sits a page or two later on the long forms
        more = facts(page_texts(source, doc_id, [p for p in (5, 6, 7) if p <= total]))
        found["address"] = more["address"]
    return {"document_id": doc_id, "county": COUNTIES.get(prefix, prefix), "version": VERSION,
            "extract": rec["result"], "status": rec["status"], "why": rec["why"], **found,
            "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def read_new() -> int:
    source = images.LocalDropSource()
    cache = rules.load_nmls()
    known = rules.known_names(cache)
    OUT.mkdir(parents=True, exist_ok=True)
    n = 0
    for d in sorted(images.IMAGES_DIR.glob("*-*")):
        doc_id = d.name
        if doc_id.split("-", 1)[0] not in COUNTIES or not source.available(doc_id):
            continue
        dest = OUT / f"{doc_id}.json"
        if dest.exists() and json.loads(dest.read_text()).get("version") == VERSION:
            continue
        try:
            rec = read_one(source, doc_id, cache, known)
        except Exception as e:  # noqa: BLE001 - one unreadable scan should not stop the rest
            print(f"{doc_id}: could not read ({e})")
            continue
        dest.write_text(json.dumps(rec, indent=1))
        n += 1
    print(f"read {n} county mortgages")
    return n


def build() -> int:
    rows = []
    for f in sorted(OUT.glob("*.json")) if OUT.exists() else []:
        r = json.loads(f.read_text())
        ex = r.get("extract") or {}
        lender = ex.get("lender_name")
        lender = lenders.alias(lender) or lenders.pretty(lender) if lender else None
        broker = ex.get("broker_name")
        broker = lenders.alias(broker, "brokers") or lenders.pretty(broker) if broker else None
        lo = ex.get("loan_officer_name")
        rows.append({
            "document_id": r["document_id"], "county": r["county"], "doc_types": ["MTGE"],
            "address": r.get("address") or "", "borrowers": [r["borrower"]] if r.get("borrower") else [],
            "loan_amount": r.get("loan_amount"), "closing_date": r.get("closing_date"),
            "recorded_date": r.get("recorded_date") or r.get("closing_date") or r["extracted_at"][:10],
            "purpose": "Not classified", "lender": lender, "lender_source": "document" if lender else None,
            "broker": broker, "lo": lenders.pretty_person(lo) if lo else None,
            "interest_rate": ex.get("interest_rate_if_shown"), "loan_type_hint": ex.get("loan_type_hint"),
            "extract_status": "done" if r.get("status") == "done" else "review",
        })
    BUILD.write_text(json.dumps({"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                 "transactions": rows}, indent=1))
    print(f"wrote {len(rows)} county mortgages to {BUILD.relative_to(ROOT)}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build", action="store_true")
    args = ap.parse_args(argv)
    return build() if args.build else (read_new() and 0)


if __name__ == "__main__":
    sys.exit(main())
