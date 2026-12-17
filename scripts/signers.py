"""Who signed for an LLC or corporate borrower.

When every borrower on a loan is a company (LLC, Inc, LP, trust...), read the signature page and
the notary acknowledgment of the mortgage PDF and pull out the people who signed for it:

    By: Joel Fried, Manager
    Name: Lev Kheyfets / Title: Managing Member
    ... personally appeared Hassib Baghdadi, Managing Member of 429 Quentin Road LLC ...

Pages are OCR'd with the same free Tesseract cache as extract.py (each page once, ever). The scan
starts at the last page and walks back until a signer is found (at most MAX_PAGES pages).
Results go to data/signers.json (committed); pull.finalize_and_save copies them onto each
transaction as t["signers"] = [{"name", "title"}].

    python scripts/signers.py            # every company-borrower loan with a PDF on hand
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
SIGNERS = ROOT / "data" / "signers.json"
MAX_PAGES = 10

ENTITY = re.compile(r"\b(LLC|L\.L\.C|INC|INCORPORATED|CORP|CORPORATION|LP|L\.P|LLP|TRUST|COMPANY|CO\.?|HOLDINGS|"
                    r"PARTNERS|PARTNERSHIP|ASSOCIATES|REALTY|PROPERTIES|DEVELOPMENT|HOUSING|FUND|CHURCH)\b", re.I)
TITLE = (r"(?:Sole\s+|Managing\s+|Authorized\s+|General\s+|Executive\s+|Vice\s+|Co-?)?"
         r"(?:Member|Manager|Signatory|Person|President|Secretary|Treasurer|CEO|Chief\s+Executive\s+Officer|"
         r"Partner|Trustee|Owner|Principal|Director)")
NAME = r"[A-Z][A-Za-z'’-]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][A-Za-z'’-]+){1,2}"
PATTERNS = [
    re.compile(rf"\bBy:?\s*({NAME})\s*[,/]?\s*(?:as\s+)?(?:its\s+|the\s+)?({TITLE})"),
    re.compile(rf"\b(?i:Name):\s*({NAME})\s*\n\s*(?i:Title):\s*({TITLE})"),
    re.compile(rf"personally\s+appeared\s+(?:before\s+me\s+)?({NAME})(?:\s*,\s*(?:as\s+)?(?:the\s+)?({TITLE}))?"),
]
LENDER_SIDE = re.compile(r"\b(BANK|N\.\s?A\.|NATIONAL\s+ASSOCIATION|LENDER|MORTGAGEE|CREDIT\s+UNION|FSB|"
                         r"Authorized\s+Officer|Notary\s+Public|SAVINGS)\b", re.I)
NOT_NAMES = re.compile(r"\b(Notary|Public|State|County|Commission|Qualified|Borrower|Lender|Mortgagor|Witness|"
                       r"Seal|Signature|Page|Exhibit|Schedule|Rider|LLC|Inc|Corp|Bank|New\s+York|Kings)\b", re.I)


def is_company_borrower(t: dict) -> bool:
    b = t.get("borrowers") or []
    return bool(b) and not t.get("is_coop") and all(ENTITY.search(x) for x in b)


def find_signers(text: str) -> list[dict]:
    lines = text.split("\n")
    out, seen = [], set()
    for pat in PATTERNS:
        for m in pat.finditer(text):
            name = re.sub(r"\s+", " ", m.group(1)).strip(" ,.")
            title = re.sub(r"\s+", " ", m.group(2) or "").strip() or None
            # "YE A KOHN Authorized" + "Signatory": a title word swallowed into the name
            tail = re.search(r"\s+(Authorized|Managing|Sole|General|Executive|Vice)$", name, re.I)
            if tail:
                name, title = name[:tail.start()], f"{tail.group(1).title()} {title or ''}".strip()
            name = re.sub(r"\s+(?:Personally|Known|Who|As|And|The|To|Me)$", "", name, flags=re.I)
            words = name.split()
            while len(words) > 2 and len(words[0].strip(".")) <= 2:  # OCR specks before the name: "Se Simon Blitz"
                words = words[1:]
            name = " ".join(words)
            if len(words) < 2:
                continue
            if NOT_NAMES.search(name) or len(name) > 40:
                continue
            line_no = text.count("\n", 0, m.start())
            context = " ".join(lines[max(0, line_no - 3): line_no + 4])
            # Lender-side signatures and the notary's own name: drop unless the block names a company borrower.
            if LENDER_SIDE.search(context) and not re.search(r"\b(LLC|L\.L\.C|INC|CORP|LP|Member|Manager)\b", context):
                continue
            key = re.sub(r"[^a-z]", "", name.lower())
            if key in seen:
                if title:
                    for s in out:
                        if s["key"] == key and not s["title"]:
                            s["title"] = title
                continue
            seen.add(key)
            out.append({"key": key, "name": name.title() if name.isupper() else name, "title": title})
    return _dedupe([{"name": s["name"], "title": s["title"]} for s in out])[:3]


def load() -> dict:
    try:
        return json.loads(SIGNERS.read_text())
    except FileNotFoundError:
        return {}


def _dedupe(signers: list[dict]) -> list[dict]:
    """Merge OCR variants of one person ("Isdac Sebbag" / "Isaac Sebbag"), keeping any title."""
    from difflib import SequenceMatcher
    out: list[dict] = []
    for s in signers:
        for o in out:
            if SequenceMatcher(None, s["name"].lower(), o["name"].lower()).ratio() >= 0.8:
                o["title"] = o["title"] or s["title"]
                break
        else:
            out.append(dict(s))
    return out


def attach(txns: list[dict]) -> None:
    """Copy cached signers onto each transaction (used by pull.finalize_and_save)."""
    cache = load()
    for t in txns:
        found = []
        for d in t.get("documents") or []:
            for s in (cache.get(d["document_id"]) or {}).get("signers") or []:
                if s["name"].lower() not in {f["name"].lower() for f in found}:
                    found.append(s)
        found = _dedupe(found)
        if found:
            t["signers"] = found
        else:
            t.pop("signers", None)


def scan(doc_id: str, source) -> dict:
    import ocr
    n = source.count(doc_id)
    pages = []
    for page in range(n, max(0, n - MAX_PAGES), -1):
        pt, _ = ocr.ocr_page(source, doc_id, page)
        pages.append(page)
        signers = find_signers(pt.text)
        if signers:
            return {"signers": signers, "pages": pages}
    return {"signers": [], "pages": pages}


def main() -> int:
    import images
    source = images.LocalDropSource()
    txns = json.loads((ROOT / "data" / "transactions.json").read_text())["transactions"]
    cache = load()
    todo = [d["document_id"] for t in txns if is_company_borrower(t) for d in t["documents"]
            if d["doc_type"] in ("MTGE", "AGMT") and d["document_id"] not in cache and source.available(d["document_id"])]
    print(f"{len(todo)} company-borrower documents to scan", flush=True)
    found = 0
    for i, doc_id in enumerate(todo, 1):
        try:
            rec = scan(doc_id, source)
        except Exception as e:  # noqa: BLE001 - a bad PDF should not stop the run
            print(f"  {doc_id}: {e}", flush=True)
            continue
        rec["scanned_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cache[doc_id] = rec
        found += bool(rec["signers"])
        if i % 20 == 0:
            SIGNERS.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n")
    SIGNERS.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n")
    print(f"signers found on {found} of {len(todo)} documents", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
