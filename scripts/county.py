"""Mortgages from counties with no open data feed (Staten Island, Ocean County NJ, Rockland County NY).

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
import acris  # noqa: E402
import rules  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "county_extractions"
BUILD = ROOT / "data" / "county.json"
GEO = ROOT / "data" / "county_geo.json"
SALES = "usep-8jbt"          # NYC Citywide Rolling Calendar Sales (last 12 months, all boroughs)
SUFFIX = {"ST": "STREET", "AVE": "AVENUE", "AV": "AVENUE", "RD": "ROAD", "PL": "PLACE", "CT": "COURT",
          "DR": "DRIVE", "LN": "LANE", "BLVD": "BOULEVARD", "TER": "TERRACE", "PKWY": "PARKWAY",
          "HWY": "HIGHWAY", "CIR": "CIRCLE", "LOOP": "LOOP", "TPKE": "TURNPIKE", "SQ": "SQUARE"}
COUNTIES = {"si": "Staten Island", "oc": "Ocean County, NJ", "rc": "Rockland County, NY", "or": "Orange County, NY", "sc": "Sullivan County, NY"}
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
    if not 2000 <= y <= datetime.now().year + 1:  # OCR slips like "1920" for "2026"
        return None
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


def street_key(address: str) -> str | None:
    """'31 Fingal St, Staten Island, New York 10312' -> '31 FINGAL STREET' (PLUTO / DOF style)."""
    first = re.split(r",|\b(?:STATEN ISLAND|NEW YORK|NY)\b", address.upper())[0]
    first = re.sub(r"[^A-Z0-9\- ]", " ", first)
    words = first.split()
    if len(words) < 2 or not re.match(r"\d", words[0]):
        return None
    words = [SUFFIX.get(w, w) for w in words]
    words = [re.sub(r"^(\d+)(ST|ND|RD|TH)$", r"\1", w) if i else w for i, w in enumerate(words)]
    return " ".join(words)


def si_enrich(rows: list[dict]) -> None:
    """Staten Island: property (BBL, map point) from PLUTO by address; purchase price from the
    city's rolling sales of the last 12 months (a sale of the same lot near the closing date)."""
    si = [r for r in rows if r["county"] == "Staten Island" and r.get("address")]
    if not si:
        return
    try:
        geo = json.loads(GEO.read_text())
    except FileNotFoundError:
        geo = {}
    for r in si:
        k = street_key(r["address"])
        r["_key"] = k
        if k and k not in geo:
            hit = acris.query(acris.PLUTO, f"borough='SI' AND address={acris.quote(k)}",
                              select="bbl,block,lot,latitude,longitude", order="bbl")
            geo[k] = hit[0] if hit else None
    GEO.write_text(json.dumps(geo, indent=1, sort_keys=True))
    sales: dict[tuple, list] = {}
    for s_ in acris.query(SALES, "borough='5' AND sale_price > 10000",
                          select="block,lot,sale_price,sale_date,address", order="sale_date"):
        sales.setdefault((int(s_["block"]), int(s_["lot"])), []).append(s_)
    for r in si:
        g = geo.get(r.pop("_key") or "", None)
        if not g:
            continue
        r["bbl"] = str(int(float(g["bbl"])))
        if g.get("latitude"):
            r["lat"], r["lon"] = float(g["latitude"]), float(g["longitude"])
        when = r.get("closing_date") or r.get("recorded_date")
        if not when:
            continue
        d0 = datetime.fromisoformat(when)
        near = [x for x in sales.get((int(g["block"]), int(g["lot"])), [])
                if -120 <= (d0 - datetime.fromisoformat(x["sale_date"][:10])).days <= 30]
        if near:
            best = min(near, key=lambda x: abs((d0 - datetime.fromisoformat(x["sale_date"][:10])).days))
            r.update(purpose="Purchase", price=float(best["sale_price"]), deed_date=best["sale_date"][:10],
                     buyers=r.get("borrowers") or [])
        elif r["purpose"] == "Not classified":
            r["purpose"] = "Rate/term refi" if not r.get("loan_type_hint") else r["purpose"]
            r["purpose_note"] = "no sale of this lot within 120 days before closing, so treated as a refinance"


NJ_STATDATA = "https://www.nj.gov/treasury/taxation/lpt/statdata.shtml"
NJ_OCEAN = "15"   # NJ county code
NJ_SUFFIX = {"LANE": "LA", "LN": "LA", "STREET": "ST", "AVENUE": "AVE", "AV": "AVE", "ROAD": "RD", "DRIVE": "DR",
             "COURT": "CT", "PLACE": "PL", "BOULEVARD": "BLVD", "TERRACE": "TER", "CIRCLE": "CIR", "WAY": "WAY",
             "PARKWAY": "PKWY", "HIGHWAY": "HWY", "TRAIL": "TRL", "SQUARE": "SQ", "TURNPIKE": "TPKE"}


def nj_key(address: str) -> str | None:
    """'74 Robin Lane, Toms River, New Jersey 08753' and '74 ROBIN LA' -> '74 ROBIN LA'."""
    first = re.split(r",", address.upper())[0]
    words = re.sub(r"[^A-Z0-9 ]", " ", first).split()
    if len(words) < 2 or not re.match(r"\d", words[0]):
        return None
    return " ".join(NJ_SUFFIX.get(w, w) for w in words)


def nj_sales() -> dict[str, list[dict]]:
    """Ocean County deed sales from NJ Treasury's SR1A files (price, deed date, address; no names)."""
    import io
    import urllib.request
    import zipfile
    page = urllib.request.urlopen(urllib.request.Request(NJ_STATDATA, headers={"User-Agent": "Mozilla/5.0"}), timeout=60).read().decode("latin-1")
    files = re.findall(r'href="(statdata/(?:YTDSR1A\d{4}|Sales\d{4})\.zip)"', page)
    latest = [f for f in files if "YTD" in f][-1:] + [f for f in files if "Sales" in f][-1:]
    out: dict[str, list[dict]] = {}
    for f in latest:
        url = NJ_STATDATA.rsplit("/", 1)[0] + "/" + f
        data = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=300).read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for ln in z.read(z.namelist()[0]).decode("latin-1").splitlines():
                if ln[:2] != NJ_OCEAN or len(ln) < 350:
                    continue
                price = int(ln[46:55] or 0) or int(ln[37:46] or 0)
                k = nj_key(ln[297:322].strip())
                d = ln[338:344]
                if price < 10000 or not k or not d.isdigit():
                    continue
                out.setdefault(k, []).append({"price": price, "date": f"20{d[:2]}-{d[2:4]}-{d[4:6]}"})
    return out


CENSUS = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"


def census_point(address: str) -> dict | None:
    """Free US Census geocoder. Tries the full address, then street + ZIP only."""
    import urllib.parse
    import urllib.request
    zip_ = re.search(r"\b(\d{5})\b(?!.*\b\d{5}\b)", address)
    tries = [address] + ([f"{address.split(',')[0]}, NJ {zip_.group(1)}"] if zip_ else [])
    for a in tries:
        q = urllib.parse.urlencode({"address": a, "benchmark": "Public_AR_Current", "format": "json"})
        try:
            with urllib.request.urlopen(f"{CENSUS}?{q}", timeout=60) as r:
                m = json.load(r)["result"]["addressMatches"]
        except Exception:  # noqa: BLE001
            return None
        if m:
            return {"lat": m[0]["coordinates"]["y"], "lon": m[0]["coordinates"]["x"]}
    return None


def nj_enrich(rows: list[dict]) -> None:
    oc = [r for r in rows if r["county"].startswith("Ocean") and r.get("address")]
    if not oc:
        return
    try:
        geo = json.loads(GEO.read_text())
    except FileNotFoundError:
        geo = {}
    for r in oc:
        k = "nj:" + r["address"].upper()
        if k not in geo:
            geo[k] = census_point(r["address"])
        if geo[k]:
            r["lat"], r["lon"] = geo[k]["lat"], geo[k]["lon"]
    GEO.write_text(json.dumps(geo, indent=1, sort_keys=True))
    sales = nj_sales()
    for r in oc:
        when = r.get("closing_date") or r.get("recorded_date")
        hits = sales.get(nj_key(r["address"]) or "", [])
        if not when:
            continue
        d0 = datetime.fromisoformat(when)
        near = [x for x in hits if -120 <= (d0 - datetime.fromisoformat(x["date"])).days <= 30]
        if near:
            best = min(near, key=lambda x: abs((d0 - datetime.fromisoformat(x["date"])).days))
            r.update(purpose="Purchase", price=float(best["price"]), deed_date=best["date"], buyers=r.get("borrowers") or [])
        elif r["purpose"] == "Not classified":
            r["purpose"] = "Rate/term refi"
            r["purpose_note"] = "no recorded sale of this address within 120 days before closing, so treated as a refinance"


def rockland_enrich(rows: list[dict]) -> None:
    """Map points for Rockland, Orange and Sullivan Counties, NY (no free sales file with prices, so purpose stays as read)."""
    rc = [r for r in rows if r["county"].endswith(", NY") and r.get("address")]
    if not rc:
        return
    try:
        geo = json.loads(GEO.read_text())
    except FileNotFoundError:
        geo = {}
    for r in rc:
        k = "ny:" + r["address"].upper()
        if k not in geo:
            geo[k] = census_point(r["address"])
        if geo[k]:
            r["lat"], r["lon"] = geo[k]["lat"], geo[k]["lon"]
    GEO.write_text(json.dumps(geo, indent=1, sort_keys=True))


def recorded_date(r: dict) -> str:
    """The recording stamp; dates of older documents quoted in the text (prior mortgages in a CEMA
    schedule, 1920s deeds) are not it, so only a date on or within a year after closing counts."""
    rec, close = r.get("recorded_date"), r.get("closing_date")
    if rec and close and 0 <= (datetime.fromisoformat(rec) - datetime.fromisoformat(close)).days <= 365:
        return rec
    if rec and not close and rec >= "2026-01-01":
        return rec
    return close or r["extracted_at"][:10]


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
            "recorded_date": recorded_date(r),
            "purpose": "Not classified", "lender": lender, "lender_source": "document" if lender else None,
            "broker": broker, "lo": lenders.pretty_person(lo) if lo else None,
            "interest_rate": ex.get("interest_rate_if_shown"), "loan_type_hint": ex.get("loan_type_hint"),
            "extract_status": "done" if r.get("status") == "done" else "review",
        })
    for r in rows:
        hint = (r.get("loan_type_hint") or "").upper()
        if "HELOC" in hint or "CREDIT" in hint:
            r["purpose"] = "HELOC / 2nd lien"
        elif "CEMA" in hint:
            r["purpose"], r["is_cema"] = "Rate/term CEMA", True
    try:
        si_enrich(rows)
    except Exception as e:  # noqa: BLE001 - the mortgages still show without the sale data
        print(f"Staten Island sale/map lookup skipped ({e})")
    try:
        nj_enrich(rows)
    except Exception as e:  # noqa: BLE001
        print(f"Ocean County sale lookup skipped ({e})")
    try:
        rockland_enrich(rows)
    except Exception as e:  # noqa: BLE001
        print(f"Rockland map lookup skipped ({e})")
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
