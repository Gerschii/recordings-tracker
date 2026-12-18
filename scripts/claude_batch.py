"""Claude fallback for documents OCR + rules couldn't finish, via the Message Batches API.

Batches cost 50% of standard and finish within 24 h, so a document submitted today is collected
on a later run. Only cropped bands of the pages holding the lender definition or the NMLS block
are sent, downscaled to 1500 px wide. The instructions are a cached system block (it is over
Haiku 5.5's 512-token minimum, so repeated requests in a batch can read it from cache; batch
caching is best-effort).
"""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import images
import ocr
import rules

ROOT = Path(__file__).resolve().parent.parent
BATCHES_FILE = ROOT / "data" / "claude_batches.json"

PRIMARY_MODEL = "claude-haiku-5-5"
FALLBACK_MODEL = "claude-sonnet-5-5"
# Standard USD per million tokens (input, output); batch = 50% of these. Haiku 5.5 rate is for prompts <= 100K.
PRICES = {PRIMARY_MODEL: (0.10, 0.50), FALLBACK_MODEL: (2.00, 10.00)}
BATCH_DISCOUNT = 0.5
CACHE_WRITE_MULT, CACHE_READ_MULT = 1.25, 0.10
CROP_WIDTH = 1500

_STR = {"type": ["string", "null"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "lender_name": _STR, "lender_nmls": _STR,
        "broker_name": _STR, "broker_nmls": _STR,
        "loan_officer_name": _STR, "loan_officer_nmls": _STR,
        "loan_type_hint": _STR, "interest_rate_if_shown": _STR,
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "source_pages": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["lender_name", "lender_nmls", "broker_name", "broker_nmls", "loan_officer_name",
                 "loan_officer_nmls", "loan_type_hint", "interest_rate_if_shown", "confidence", "source_pages"],
    "additionalProperties": False,
}

SYSTEM = """You read cropped regions of mortgages and mortgage agreements recorded with the New York City \
Register and extract who made the loan. Return only the requested JSON.

Where the information usually is:
- The Fannie Mae/Freddie Mac New York security instrument (Form 3033) and the New York Consolidation, \
Extension and Modification Agreement (Form 3172) and gap mortgage define the parties near the top of page 1, \
for example: (C) "Lender" is ACME BANK, N.A.. Lender is a national association organized and existing under \
the laws of the United States. Commercial mortgages often name the lender in a parenthetical instead: \
... to ACME CAPITAL LLC, a New York limited liability company ("Lender").
- The originator block required by the SAFE Act is usually in the page-1 header or above the signatures on \
the last pages: "Loan Originator Organization: <company> NMLS ID: <digits>" and "Loan Originator: <person> \
NMLS ID: <digits>". Some lenders label them "Mortgage Broker", "Individual Loan Originator" or "Loan Officer".

Fields:
- lender_name / lender_nmls: the party the instrument defines as "Lender". MERS (Mortgage Electronic \
Registration Systems, Inc.) is only a nominee: never return MERS as the lender. Copy the name as printed, \
without "its successors and/or assigns", ISAOA or ATIMA, and without the entity description that follows it. \
If the Loan Originator Organization is the same company as the lender, its NMLS ID is the lender_nmls.
- broker_name / broker_nmls: the Loan Originator Organization (or Mortgage Broker) only when it is a \
different company from the lender; otherwise null.
- loan_officer_name / loan_officer_nmls: the individual Loan Originator (loan officer) and their NMLS ID.
- NMLS IDs: digits only, exactly as printed. Never swap the company NMLS and the individual NMLS: the \
company number usually sits next to the organization, the individual number next to the person.
- loan_type_hint: one short label if the document says so: "HELOC / line of credit" (credit line mortgage), \
"CEMA", "reverse mortgage", "construction" (building loan), "commercial", "modification"; otherwise null.
- interest_rate_if_shown: the note rate as printed (e.g. "6.875%"), otherwise null.
- confidence: high if every non-null field was read clearly; medium if some characters were hard to read; \
low if the regions are illegible, from the wrong document, or the lender is uncertain.
- source_pages: the page numbers, as labelled, where you found the values.

OCR text of the same pages may be included as a hint. It can contain character errors (0 for O, 1 for I, \
dropped letters); trust the image over the OCR text. Return null rather than guess."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cost(model: str, u: dict) -> float:
    pin, pout = PRICES[model]
    return BATCH_DISCOUNT * (u.get("input_tokens", 0) * pin + u.get("cache_creation_input_tokens", 0) * pin * CACHE_WRITE_MULT
                             + u.get("cache_read_input_tokens", 0) * pin * CACHE_READ_MULT
                             + u.get("output_tokens", 0) * pout) / 1e6


BLOCK_LINE = re.compile(r"Lender\W{0,3}\s+is\b|N\s?M\s?L\s?S|" + rules.ORIG + r"|Mortgage\s+Broker|L[o0]an\s+[O0]fficer|\(\W?Lender\W?\)", re.I)


def crops(source, document_id: str, pages: dict[int, "ocr.PageText"]) -> list[tuple[int, bytes]]:
    """PNG crops around the lender / NMLS lines of the OCR'd pages; whole first+last page if none found."""
    out = []
    for p, pt in sorted(pages.items()):
        hits = [ln for ln in pt.lines if BLOCK_LINE.search(ln.text)]
        if not hits or not pt.height:
            continue
        img = ocr.preprocess(source.load(document_id, p))
        H = img.height
        clusters: list[list] = []
        for ln in hits:
            if clusters and ln.top - clusters[-1][-1].bottom < 0.15 * H:
                clusters[-1].append(ln)
            else:
                clusters.append([ln])
        for c in clusters:
            top = max(0, int(c[0].top - 0.04 * H))
            bottom = min(H, int(c[-1].bottom + 0.10 * H))
            out.append((p, images.encode_png(img.crop((0, top, img.width, bottom)), CROP_WIDTH)))
    if not out:
        total = source.count(document_id)
        for p in sorted({1, total}):
            out.append((p, images.encode_png(ocr.preprocess(source.load(document_id, p)), CROP_WIDTH)))
    return out


def build_request(document_id: str, doc: dict, model: str, regions: list[tuple[int, bytes]], ocr_hint: dict) -> dict:
    content = []
    for p, png in regions:
        content.append({"type": "text", "text": f"Page {p} (cropped region):"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                     "data": base64.standard_b64encode(png).decode()}})
    hint = {k: v for k, v in ocr_hint.items() if k in rules.FIELDS and v}
    content.append({"type": "text", "text": (
        f"ACRIS document {document_id}, type {doc['doc_type']}, amount ${doc['amount']:,.2f}, recorded "
        f"{doc['recorded_date']}. OCR hint (may contain errors): {json.dumps(hint) if hint else 'none'}. "
        "Extract the fields.")})
    return {"custom_id": document_id, "params": {
        "model": model, "max_tokens": 3000,
        "system": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": content}],
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
    }}


def load_batches() -> dict:
    try:
        return json.loads(BATCHES_FILE.read_text())
    except FileNotFoundError:
        return {}


def save_batches(b: dict):
    BATCHES_FILE.write_text(json.dumps(b, indent=1, sort_keys=True))


def submit(client, requests: list[dict], model: str) -> str:
    batch = client.messages.batches.create(requests=requests)
    b = load_batches()
    b[batch.id] = {"model": model, "created_at": _now(), "status": batch.processing_status,
                   "documents": [r["custom_id"] for r in requests], "collected": False}
    save_batches(b)
    return batch.id


def collect(client) -> list[dict]:
    """Results of every ended, uncollected batch: [{document_id, model, batch_id, result|None, usage, cost, error}]."""
    from lenders import is_mers
    out = []
    b = load_batches()
    for batch_id, info in b.items():
        if info.get("collected"):
            continue
        batch = client.messages.batches.retrieve(batch_id)
        info["status"] = batch.processing_status
        if batch.processing_status != "ended":
            continue
        for res in client.messages.batches.results(batch_id):
            item = {"document_id": res.custom_id, "model": info["model"], "batch_id": batch_id,
                    "result": None, "usage": {}, "cost_usd": 0.0, "error": None}
            if res.result.type == "succeeded":
                msg = res.result.message
                u = msg.usage
                item["usage"] = {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                                 "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
                                 "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0}
                item["cost_usd"] = round(cost(info["model"], item["usage"]), 6)
                if msg.stop_reason == "refusal":
                    item["error"] = "refusal"
                elif msg.stop_reason == "max_tokens":
                    item["error"] = "max_tokens"
                else:
                    text = next((c.text for c in msg.content if c.type == "text"), None)
                    try:
                        r = json.loads(text)
                        for k in ("lender_nmls", "broker_nmls", "loan_officer_nmls"):
                            r[k] = rules._nmls(r.get(k))
                        if r.get("lender_name") and is_mers(r["lender_name"]):
                            r["lender_name"], r["confidence"] = None, "low"
                        item["result"] = r
                    except (TypeError, json.JSONDecodeError):
                        item["error"] = "unparseable output"
            elif res.result.type == "errored":
                item["error"] = f"errored: {res.result.error.error.type}"
            else:
                item["error"] = res.result.type  # canceled / expired
            out.append(item)
        info["collected"] = True
        info["collected_at"] = _now()
    save_batches(b)
    return out
