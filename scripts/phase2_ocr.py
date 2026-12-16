"""Phase 2 hooks: pull the recorded mortgage image from ACRIS and OCR page 1.

Goal per transaction: loan officer name, loan officer NMLS ID, broker, and the true lender
when MERS is the only party_type 2 listed.

Status: the text parser (`parse_page1`) works on OCR text and is unit-tested. The image
fetch and OCR are stubs: wire them up, then run `python scripts/pull.py --ocr`.

Integration contract with pull.py:
  - pull.py calls `enrich(txn)` for each transaction that has `ocr is None` when --ocr is set.
  - `enrich` returns a dict that is stored on the transaction under "ocr":
        {"loan_officer", "loan_officer_nmls", "company_nmls", "broker", "true_lender", "source_doc"}
  - If `true_lender` is found and the transaction's lender is empty (MERS-only), the
    dashboard shows the OCR lender. pull.py never overwrites a stored OCR result.
"""
from __future__ import annotations

import re

# The ACRIS web viewer for a document. Page images are served behind this viewer;
# confirm the image endpoint and its terms of use before automating it.
ACRIS_VIEWER = "https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentImageView?doc_id={doc_id}"
ACRIS_DETAIL = "https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentDetail?doc_id={doc_id}"


def fetch_page_image(document_id: str, page: int = 1) -> bytes | None:
    """TODO(phase 2): return page `page` of the recorded document as image bytes (TIFF/PNG/PDF)."""
    return None


def ocr_image(image: bytes) -> str:
    """TODO(phase 2): OCR the image, e.g. pytesseract.image_to_string(PIL.Image.open(BytesIO(image)))."""
    raise NotImplementedError


_NMLS = r"(?:NMLS|N\.M\.L\.S\.)\s*(?:ID|#|NO\.?|NUMBER)?\s*[:#]?\s*(\d{3,8})"
_PATTERNS = {
    "loan_officer": re.compile(
        r"(?:LOAN\s+ORIGINATOR|LOAN\s+OFFICER|INDIVIDUAL\s+(?:LOAN\s+)?ORIGINATOR)(?:'S)?\s*(?:NAME)?\s*[:\-]?\s*"
        r"((?!NMLS\b)[A-Z][A-Za-z.'\-]*(?:\s+(?!NMLS\b|ID\b)[A-Z][A-Za-z.'\-]*){1,3})", re.I),
    "loan_officer_nmls": re.compile(
        r"(?:LOAN\s+ORIGINATOR|LOAN\s+OFFICER|INDIVIDUAL)[^\n]{0,80}?" + _NMLS, re.I),
    "company_nmls": re.compile(r"(?:ORGANIZATION|COMPANY|LENDER|ENTITY)[^\n]{0,60}?" + _NMLS, re.I),
    "broker": re.compile(r"(?:MORTGAGE\s+BROKER|BROKER)\s*(?:NAME)?\s*[:\-]\s*([^\n,]{3,80})", re.I),
    # Uniform Instrument definition: (C) "Lender" is ACME BANK, N.A.  Lender is a ...
    "true_lender": re.compile(r"[\"“”]?LENDER[\"“”]?\s+IS\s+(.{3,120}?)(?:\.\s+LENDER\s+IS|\s+LENDER\s+IS\s+A|,?\s+A\s+"
                              r"(?:NATIONAL|CORPORATION|LIMITED|STATE|FEDERAL|NEW YORK|DELAWARE)|\n)", re.I),
}


def parse_page1(text: str) -> dict:
    """Extract phase-2 fields from page-1 OCR text. Missing fields are None."""
    out = {}
    for field, pat in _PATTERNS.items():
        m = pat.search(text)
        out[field] = re.sub(r"\s+", " ", m.group(1)).strip(" ,.;") if m else None
    if out["true_lender"] and re.search(r"MORTGAGE ELECTRONIC REGISTRATION", out["true_lender"], re.I):
        out["true_lender"] = None
    return out


def enrich(txn: dict) -> dict | None:
    """Phase-2 entry point called by pull.py. Returns None until the fetch/OCR stubs are implemented."""
    doc_id = txn["document_id"]
    image = fetch_page_image(doc_id, 1)
    if image is None:
        return None
    result = parse_page1(ocr_image(image))
    result["source_doc"] = doc_id
    return result
