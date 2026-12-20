"""Extra facts read from each mortgage PDF, decided before the big scanning run so nothing
has to be scanned twice.

From pages OCR'd anyway (free Tesseract cache shared with extract.py):
  presenter      the closing / title agent that sent the document for recording
                 (ACRIS cover page, "PRESENTER:" column)
  program        FHA / VA / reverse (HECM) / credit line / Fannie-Freddie uniform form
  maturity       "pay the debt in full not later than <date>", giving the term in years
  rate           the interest rate, only where the document prints one (ARM riders, some notes)
  riders         riders attached: adjustable rate, 1-4 family, condominium, second home,
                 prepayment, balloon, interest-only. Read from page titles. Pages not OCR'd
                 yet get a quick read of just their top strip (cached as page-N.head.txt).

Results: data/docfacts.json (committed); pull.finalize_and_save copies them onto each loan.

    python scripts/docfacts.py
"""
from __future__ import annotations

import csv
import io
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
FACTS = ROOT / "data" / "docfacts.json"
VERSION = 4   # 3: CEMA rate only from the consolidated note; 4: business-purpose / construction programs

RIDERS = [
    ("Adjustable rate", r"(?:FIXED/)?ADJUSTABLE\s+RATE"), ("1-4 family", r"1-4\s+FAMILY"),
    ("Condominium", r"CONDOMINIUM"), ("Second home", r"SECOND\s+HOME"), ("PUD", r"PLANNED\s+UNIT\s+DEVELOPMENT"),
    ("Prepayment", r"PREPAYMENT(?:\s+PENALTY)?"), ("Balloon", r"BALLOON"), ("Interest-only", r"INTEREST[\s-]+ONLY"),
]
RIDER_HEAD = re.compile(r"(" + "|".join(p for _, p in RIDERS) + r")[\w\s/-]{0,20}?\s+RIDER\b", re.I)
PROGRAMS = [  # first match wins
    ("Reverse (HECM)", r"Home\s+Equity\s+Conversion|Reverse\s+Mortgage"),
    ("FHA", r"FHA\s+Case\s+(?:No|Number)|Federal\s+Housing\s+(?:Administration|Commissioner)"),
    ("VA", r"VA\s+(?:Loan|Case)\s+(?:No|Number)|Department\s+of\s+Veterans\s+Affairs"),
    ("Credit line", r"Home\s+Equity\s+Line|Credit\s+Line\s+(?:Mortgage|Agreement)|Line\s+of\s+Credit\s+Mortgage"),
    ("Business purpose / DSCR", r"BUSINESS\s+PURPOSE|DEBT\s+SERVICE\s+COVERAGE|DSCR|NON[\s-]+OWNER[\s-]+OCCUPIED|not\s+for\s+personal,?\s+family"),
    ("Construction", r"CONSTRUCTION\s+LOAN\s+AGREEMENT|BUILDING\s+LOAN\s+AGREEMENT"),
    ("Conventional (uniform form)", r"Form\s+3033|Fannie\s+Mae/Freddie\s+Mac\s+UNIFORM"),
]
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
MATURITY = re.compile(rf"(?:not\s+later\s+than|Maturity\s+Date[\s:,]+(?:is\s+)?)(?:the\s+)?({MONTHS})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})", re.I)
RATE = re.compile(r"(?:yearly\s+rate\s+of\s+|Interest\s+at\s+the\s+rate\s+of\s+|interest\s+rate\s+(?:of|is|will\s+be)\s+|"
                  r"initial\s+(?:fixed\s+)?(?:interest\s+)?rate\s+(?:of\s+)?)(\d{1,2}\.\d{1,4})\s*%", re.I)
NOTE_MATURITY = re.compile(rf"If,?\s+on\s+({MONTHS})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}}),?\s+I\s+still\s+owe", re.I)
ARM = re.compile(r"^\W*(?:FIXED/)?ADJUSTABLE\s+RATE\s+NOTE\b", re.M)  # a note's own title, not the rider checklist


NUM_WORDS = {"twelve": 12, "twenty-four": 24, "thirty-six": 36, "forty-eight": 48, "sixty": 60, "one": 1, "two": 2,
             "three": 3, "four": 4, "five": 5, "six": 6}


def prepay(text: str) -> dict | None:
    """Prepayment penalty terms from a prepayment rider: period and charge.

    "within the first 60 month(s)" + "FIVE percent (5.000 %) if within the first year; FOUR ..." -> 5-4-3-2-1%
    "interest that would accrue during a six (6)-month period" -> 6 months' interest
    """
    t = re.sub(r"\s+", " ", text)
    m = re.search(r"within\s+(?:the\s+first\s+)?(?:[A-Za-z-]+\s*)?[({]?\s*(\d{1,3})\s*[)}]?\s*month", t, re.I)
    months = int(m.group(1)) if m else None
    if months is None:
        m = re.search(r"within\s+(?:the\s+first\s+)?(\w+)\s+\(?\d*\)?\s*years?", t, re.I)
        if m and m.group(1).lower() in NUM_WORDS:
            months = 12 * NUM_WORDS[m.group(1).lower()]
    start = re.search(r"prepayment\s+(?:charge|fee|penalty)\s+(?:will\s+be|will\s+equal|shall\s+be|of|in\s+an\s+amount)|Prepayment\s+Penalty\s+of|"
                      r"pay\s+a\s+Prepayment\s+charge\s+in\s+an\s+amount|DECLINING|Hard\s*-", t, re.I)
    body = t[start.start():start.start() + 1500] if start else ""
    charge = None
    if re.search(r"interest\s+that\s+would\s+accrue\s+during\s+a\s+(\w+)\s*\(?(\d+)?\)?[\s-]*month", t, re.I):
        n = re.search(r"interest\s+that\s+would\s+accrue\s+during\s+a\s+(\w+)\s*\(?(\d+)?\)?[\s-]*month", t, re.I)
        k = int(n.group(2)) if n.group(2) else NUM_WORDS.get(n.group(1).lower())
        charge = f"{k} months' interest" if k else "months of interest"
    else:
        pcts = []
        for p in re.finditer(r"\(?\s*(\d{1,2}(?:\.\d{1,3})?)\s*%", body):
            v = float(p.group(1))
            if v == 20 or v > 10:
                continue  # the 20% a year that can be prepaid free
            if pcts and v >= pcts[-1] and len(pcts) > 1:
                break  # the schedule repeated
            pcts.append(v)
        if pcts:
            charge = "-".join(f"{v:g}" for v in pcts) + "%"
    if not months and not charge:
        return None
    return {"months": months, "charge": charge,
            "label": " ".join(x for x in [charge or "penalty", f"for {months // 12} yr" if months and months % 12 == 0 else (f"for {months} mo" if months else "")] if x)}


def words(tsv: str):
    out = []
    for r in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if r.get("level") == "5" and (r.get("text") or "").strip():
            out.append((int(r["block_num"]), int(r["par_num"]), int(r["line_num"]), int(r["left"]), int(r["top"]), r["text"]))
    return out


def presenter(tsv: str) -> str | None:
    """The left column under 'PRESENTER: RETURN TO:' on the ACRIS cover page."""
    ws = words(tsv)
    lab = [w for w in ws if w[5].upper().startswith("PRESENTER")]
    ret = [w for w in ws if w[5].upper().startswith("RETURN") and lab and abs(w[4] - lab[0][4]) < 30]
    if not lab:
        return None
    y0, x_split = lab[0][4], (ret[0][3] - 10 if ret else 10 ** 6)
    below = sorted({w[4] for w in ws if y0 + 10 < w[4] < y0 + 400})
    for y in below:  # first non-empty line below the labels, left column only
        line = [w for w in ws if abs(w[4] - y) < 8 and w[3] < x_split]
        text = " ".join(w[5] for w in sorted(line, key=lambda w: w[3])).strip(" |,")
        if len(re.sub(r"[^A-Za-z]", "", text)) >= 4:
            return re.sub(r"\s+", " ", text)
    return None


CEMA_RE = re.compile(r"CONSOLIDATION,?\s+EXTENSION\s+AND\s+MODIFICATION|CONSOLIDATED\s+NOTE", re.I)
# Pages that copy or list the OLD loans being consolidated: their rates are not the new loan's.
OLD_LOAN_PAGE = re.compile(r"EXHIBIT\s+[AB]\b|SCHEDULE\s+[AB]\b|SCHEDULE\s+OF\s+(?:EXISTING\s+)?MORTGAGES|LIST\s+OF\s+MORTGAGES|"
                           r"EXISTING\s+MORTGAGES?|PRIOR\s+MORTGAGES?|MORTGAGES?\s+BEING\s+CONSOLIDATED", re.I)
NEW_NOTE_CTX = re.compile(r"CONSOLIDATED\s+NOTE|NEW\s+NOTE|(?:ADJUSTABLE\s+RATE|FIXED\s+RATE)?\s*NOTE\s+(?:DATED|of\s+even\s+date)", re.I)


def new_loan_rate(pages: dict[int, str], heads: dict[int, str]) -> float | None:
    """The interest rate of the loan being recorded. In a CEMA the document also carries the old
    mortgages (schedules, copies of prior notes), so a rate counts only when it is stated for the
    consolidated note, on a page that is not one of the old-loan schedules; otherwise none."""
    full = "\n".join(pages[p] for p in sorted(pages))
    if not CEMA_RE.search(full):
        r = RATE.search(full)
        return float(r.group(1)) if r and 0.5 <= float(r.group(1)) <= 20 else None
    for p in sorted(pages):
        head = heads.get(p) or "\n".join(pages[p].split("\n")[:6])
        if OLD_LOAN_PAGE.search(head):
            continue
        flat = re.sub(r"\s+", " ", pages[p])
        for r in RATE.finditer(flat):
            before = flat[max(0, r.start() - 400):r.start()]
            if NEW_NOTE_CTX.search(before) and not OLD_LOAN_PAGE.search(before[-200:]) and 0.5 <= float(r.group(1)) <= 20:
                return float(r.group(1))
    return None


def facts_from_text(pages: dict[int, str], heads: dict[int, str], closing: str | None) -> dict:
    full = "\n".join(pages[p] for p in sorted(pages))
    riders = set()
    for p in set(pages) | set(heads):
        head = heads.get(p) or "\n".join(pages.get(p, "").split("\n")[:4])
        if re.search(r"\[|check\s+box|applicable", head, re.I):
            continue  # the rider checklist, not a rider
        for m in RIDER_HEAD.finditer(head):
            for label, pat in RIDERS:
                if re.match(pat, m.group(1), re.I):
                    riders.add(label)
    program = next((label for label, pat in PROGRAMS if re.search(pat, full, re.I)), None)
    maturity = term = None
    m = MATURITY.search(full) or NOTE_MATURITY.search(full)
    if m:
        try:
            maturity = datetime.strptime(f"{m.group(1)[:3]} {m.group(2)} {m.group(3)}", "%b %d %Y").date().isoformat()
        except ValueError:
            maturity = None
    if maturity and closing:
        yrs = (date.fromisoformat(maturity) - date.fromisoformat(closing)).days / 365.25
        term = round(yrs) if 0.5 < yrs < 41 else None
        if term is None:
            maturity = None
    rate = new_loan_rate(pages, heads)
    if ARM.search(full) or "Adjustable rate" in riders:
        riders.add("Adjustable rate")
    return {"riders": sorted(riders), "program": program, "maturity": maturity, "term_years": term, "rate": rate}


def head_text(source, doc_id: str, page: int) -> str:
    """OCR just the top strip of a page (rider titles), cached."""
    import ocr
    f = source.folder(doc_id) / "ocr" / f"page-{page}.head.txt"
    if f.exists():
        return f.read_text()
    img = source.load(doc_id, page)
    w, h = img.size
    tsv = ocr.run_tesseract(ocr.preprocess(img.crop((0, 0, w, max(1, int(h * 0.14))))))
    text = ocr.parse_tsv(tsv, page).text
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    return text


def scan(doc_id: str, source, closing: str | None) -> dict:
    import ocr
    folder = source.folder(doc_id) / "ocr"
    n = source.count(doc_id)
    pages, heads = {}, {}
    pres = None
    pp = None
    for p in range(1, n + 1):
        f = folder / f"page-{p}.tsv"
        if f.exists():
            tsv = f.read_text()
            pages[p] = ocr.parse_tsv(tsv, p).text
            if p == 1:
                pres = presenter(tsv)
        elif p > 1:
            heads[p] = head_text(source, doc_id, p)
    for p in range(2, n + 1):  # a prepayment rider: read it in full (and the page after) for the terms
        head = heads.get(p) or "\n".join((pages.get(p) or "").split("\n")[:4])
        if re.search(r"PREPAYMENT[\w\s/-]{0,20}?RIDER", head, re.I) and not re.search(r"\[|check\s+box", head, re.I):
            text = ""
            for q in (p, p + 1):
                if q <= n:
                    pt, _ = ocr.ocr_page(source, doc_id, q)
                    pages[q] = pt.text
                    text += pt.text + "\n"
            pp = prepay(text)
            break
    facts = facts_from_text(pages, heads, closing)
    if pp or "Prepayment" in facts["riders"]:
        facts["prepay"] = pp or {"months": None, "charge": None, "label": "yes (terms not read)"}
    return {"presenter": pres, **facts, "pages": n}


def load() -> dict:
    try:
        return json.loads(FACTS.read_text())
    except FileNotFoundError:
        return {}


def attach(txns: list[dict]) -> None:
    cache = load()
    for t in txns:
        merged: dict = {}
        for d in t.get("documents") or []:
            f = cache.get(d["document_id"])
            if not f:
                continue
            for k in ("presenter", "program", "maturity", "term_years", "rate", "prepay"):
                if f.get(k) and not merged.get(k):
                    merged[k] = f[k]
            merged["riders"] = sorted(set(merged.get("riders") or []) | set(f.get("riders") or []))
        for k in ("presenter", "program", "maturity", "term_years", "rate", "prepay", "riders"):
            if merged.get(k):
                t[k] = merged[k]
            else:
                t.pop(k, None)


def _scan_one(doc_id: str, closing: str | None):
    import images
    try:
        rec = scan(doc_id, images.LocalDropSource(), closing)
    except Exception as e:  # noqa: BLE001 - one bad PDF should not stop the run
        return doc_id, None, str(e)
    rec["v"] = VERSION
    rec["read_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return doc_id, rec, None


def main() -> int:
    import images
    source = images.LocalDropSource()
    txns = json.loads((ROOT / "data" / "transactions.json").read_text())["transactions"]
    cache = load()
    todo = [(d["document_id"], t.get("closing_date")) for t in txns if not t.get("is_coop") for d in t["documents"]
            if d["doc_type"] in ("MTGE", "AGMT") and (cache.get(d["document_id"]) or {}).get("v") != VERSION
            and source.available(d["document_id"])]
    print(f"{len(todo)} documents to read for extra facts", flush=True)
    import os
    from concurrent.futures import ProcessPoolExecutor, as_completed
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # one Tesseract thread per worker process
    workers = max(1, int(os.environ.get("OCR_WORKERS", os.cpu_count() or 1)))
    with ProcessPoolExecutor(workers) as pool:
        futs = {pool.submit(_scan_one, doc_id, closing): doc_id for doc_id, closing in todo}
        for i, fut in enumerate(as_completed(futs), 1):
            doc_id, rec, err = fut.result()
            if err:
                print(f"  {doc_id}: {err}", flush=True)
                continue
            cache[doc_id] = rec
            if i % 25 == 0:
                FACTS.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n")
                print(f"  {i}/{len(todo)}", flush=True)
    FACTS.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n")
    print("done", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
