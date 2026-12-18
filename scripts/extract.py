#!/usr/bin/env python3
"""Phase 2: lender / broker / loan officer for every stored Brooklyn MTGE and AGMT.

Cheapest path first:
  1. Tesseract OCR (free), page 1 then the last 3 pages, then the rest, stopping as soon as the
     lender definition and the NMLS originator block are found. Each page is OCR'd once (cached).
  2. Regex rules for the Fannie/Freddie NY instrument and NY CEMA forms; OCR typos snapped to
     known names (data/aliases.json, data/nmls/); NMLS verification from data/nmls/.
  3. Claude (Message Batches, half price) only for documents with a missing field or a failed
     verification, cropped to the relevant page regions, at most MAX_CLAUDE_DOCS_PER_RUN per run
     (default 50). The rest wait on the needs-review list.

    python scripts/extract.py --no-claude --from 2026-11-23 --to 2026-11-30   # OCR + rules only, print hit rate
    python scripts/extract.py                       # full run (collects finished batches, submits new ones)
    python scripts/extract.py --manifest --from 2026-11-23 --to 2026-11-30   # list docs + drop folders
    python scripts/extract.py --apply-only          # re-merge cached results (e.g. after editing data/nmls/)

Per-document results: data/extractions/<document_id>.json (committed). Run report: data/run_log.json.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_batch as CB  # noqa: E402
import images  # noqa: E402
import ocr  # noqa: E402
import rules  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
EXTRACT_DIR = ROOT / "data" / "extractions"
MANIFEST = ROOT / "data" / "review" / "sample_manifest.csv"
RUN_LOG = ROOT / "data" / "run_log.json"
LIEN_TYPES = ("MTGE", "AGMT")
ACRIS_VIEWER = "https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentImageView?doc_id={}"
CLAUDE_STATES = ("needs_claude", "escalate", "claude_retry")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_extractions() -> dict[str, dict]:
    out = {}
    if EXTRACT_DIR.is_dir():
        for f in EXTRACT_DIR.glob("*.json"):
            out[f.stem] = json.loads(f.read_text())
    return out


def save_record(rec: dict):
    EXTRACT_DIR.mkdir(parents=True, exist_ok=True)
    rec["updated_at"] = _now()
    (EXTRACT_DIR / f"{rec['document_id']}.json").write_text(json.dumps(rec, indent=1))


def lien_docs(txns, date_from=None, date_to=None):
    for t in txns:
        if (date_from and t["recorded_date"] < date_from) or (date_to and t["recorded_date"] > date_to):
            continue
        for d in t["documents"]:
            if d["doc_type"] in LIEN_TYPES:
                yield t, d


def result_fields(r: dict, confidence: str, pages: list[int]) -> dict:
    out = {k: r.get(k) for k in rules.FIELDS}
    out.update(loan_type_hint=r.get("loan_type_hint"), interest_rate_if_shown=r.get("interest_rate_if_shown"),
               confidence=confidence, source_pages=pages)
    return out


def rules_confidence(r: dict, why: list[str], mean_conf: float, acris_lender: bool = False) -> str:
    if why or not (r.get("lender_name") or acris_lender) or mean_conf < 55:
        return "low"
    v = [s for s in r["verification"].values() if s]
    return "high" if v and all(s == "verified" for s in v) else "medium"


# ---------------------------------------------------------------- stage 1+2: OCR + rules

def ocr_and_rules(source, doc: dict, cache: dict, known: dict) -> tuple[dict, int, int]:
    """Progressive OCR. Returns (record, pages OCR'd now, pages read from cache)."""
    doc_id = doc["document_id"]
    total = source.count(doc_id)
    texts: dict[int, str] = {}
    pts: dict[int, ocr.PageText] = {}
    new = cached = 0
    r = {}
    queue = images.page_order(total)
    while queue:
        p = queue.pop(0)
        if p in pts:
            continue
        pt, from_cache = ocr.ocr_page(source, doc_id, p)
        pts[p], texts[p] = pt, pt.text
        cached += from_cache
        new += not from_cache
        page = rules.parse(pt.text)
        if ocr.needs_reread(pt) and not (page.get("loan_officer_name") and page.get("loan_officer_nmls")):
            texts[p] += "\n" + "\n".join(ocr.reread_block(source, doc_id, p, pt))  # packed footer block
        if p in (2, 3):  # the form's "Page x of N" footer predicts the signature page (+/- 1)
            sig = rules.signature_page(p, pt.text)
            if sig:
                queue = [q for q in (sig, sig + 1, sig - 1) if 1 <= q <= total and q not in pts] + queue
        r = rules.parse("\n".join(texts[k] for k in sorted(texts)))
        if rules.complete(r, bool(doc.get("acris_lenders"))):
            break
    r = rules.finalize(r, cache, known, doc.get("acris_lenders"))
    why = rules.needs_claude(r, bool(doc.get("acris_lenders")))
    mean_conf = round(sum(t.mean_conf for t in pts.values()) / len(pts), 1) if pts else 0.0
    conf = rules_confidence(r, why, mean_conf, bool(doc.get("acris_lenders")))
    rec = {
        "document_id": doc_id, "doc_type": doc["doc_type"], "recorded_date": doc["recorded_date"],
        "status": "needs_claude" if why else "done", "method": "rules",
        "result": result_fields(r, conf, sorted(texts)), "rules_result": result_fields(r, conf, sorted(texts)),
        "verification": r["verification"], "why": why,
        "flags": {k: r[k] for k in ("saw_nmls", "saw_lender_def", "saw_broker_anchor", "saw_lo_anchor", "saw_block")},
        "ocr": {"pages_total": total, "pages_ocred": sorted(texts), "mean_conf": mean_conf},
        "image_source": source.name, "acris_lenders": doc.get("acris_lenders") or [],
        "claude": [], "extracted_at": _now(),
    }
    return rec, new, cached


def _ocr_one(job):
    source, doc, cache, known = job
    try:
        rec, new, cached = ocr_and_rules(source, doc, cache, known)
        return doc["document_id"], rec, new, cached, None
    except Exception as e:
        return doc["document_id"], None, 0, 0, f"{type(e).__name__}: {e}"


def _run_ocr(todo, source, cache, known, workers):
    """OCR + rules for each document, several documents at once (one per CPU core). Yields as they finish."""
    jobs = [(source, d, cache, known) for d in todo]
    if workers == 1 or len(jobs) < 2:
        yield from map(_ocr_one, jobs)
        return
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor(workers) as ex:
        yield from ex.map(_ocr_one, jobs)


# ---------------------------------------------------------------- stage 3: Claude results

def apply_claude(rec: dict, item: dict, cache: dict, known: dict):
    att = next((a for a in reversed(rec["claude"]) if a.get("batch_id") == item["batch_id"]), None)
    if att is None:
        att = {"batch_id": item["batch_id"], "model": item["model"]}
        rec["claude"].append(att)
    att.update(usage=item["usage"], cost_usd=item["cost_usd"], error=item["error"], result=item["result"],
               collected_at=_now())
    r = item["result"]
    if r is None:
        retryable = item["error"] and (item["error"].startswith("errored") or item["error"] in ("expired", "canceled"))
        tries = sum(1 for a in rec["claude"] if a.get("model") == item["model"])
        rec["status"] = "claude_retry" if retryable and tries < 2 else "needs_review"
        rec["why"] = rec.get("why", []) + [f"Claude: {item['error']}"]
        return
    merged = dict(r)
    for k, v in (rec.get("rules_result") or {}).items():  # fill gaps from the OCR result
        if k in rules.FIELDS and not merged.get(k) and v:
            merged[k] = v
    merged.update({k: rec.get("flags", {}).get(k) for k in ("saw_nmls", "saw_lender_def", "saw_broker_anchor", "saw_lo_anchor", "saw_block")})
    fin = rules.finalize(merged, cache, known, rec.get("acris_lenders"))
    why = rules.needs_claude(fin, bool(rec.get("acris_lenders")))
    conf = r.get("confidence", "low")
    rec.update(method=f"claude:{item['model']}", verification=fin["verification"],
               result={**{k: fin.get(k) for k in rules.FIELDS}, "loan_type_hint": r.get("loan_type_hint"),
                       "interest_rate_if_shown": r.get("interest_rate_if_shown"), "confidence": conf,
                       "source_pages": r.get("source_pages") or []}, extracted_at=_now())
    bad = not fin.get("lender_name") or conf == "low" or any(s == "mismatch" for s in fin["verification"].values())
    if not bad:
        rec["status"], rec["why"] = "done", []
    elif item["model"] == CB.PRIMARY_MODEL:
        rec["status"], rec["why"] = "escalate", why or ["low confidence"]
    else:
        rec["status"], rec["why"] = "needs_review", why or ["low confidence"]


def select_for_claude(records: dict, scope: set, in_flight: set, cap: int, claude_on: bool) -> tuple[list, list]:
    """(documents to send this run, documents left waiting). Newest first; never re-sends in-flight docs."""
    candidates = sorted((r for r in records.values() if r["status"] in CLAUDE_STATES
                         and r["document_id"] not in in_flight and r["document_id"] in scope),
                        key=lambda r: (r.get("recorded_date", ""), r["document_id"]), reverse=True)
    if not claude_on:
        return [], candidates
    return candidates[:max(cap, 0)], candidates[max(cap, 0):]


# ---------------------------------------------------------------- reports

def write_manifest(txns, date_from, date_to, source, records):
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    rows = 0
    with MANIFEST.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["document_id", "doc_type", "amount", "recorded_date", "address", "unit", "purpose",
                    "acris_lender", "mers", "images_present", "status", "acris_viewer_url", "drop_folder"])
        for t, d in sorted(lien_docs(txns, date_from, date_to), key=lambda x: (x[1]["recorded_date"], x[1]["document_id"])):
            w.writerow([d["document_id"], d["doc_type"], d["amount"], d["recorded_date"], t["address"], t["unit"],
                        t["purpose"], t.get("lender_raw") or "", t["mers"], source.available(d["document_id"]),
                        (records.get(d["document_id"]) or {}).get("status", ""), ACRIS_VIEWER.format(d["document_id"]),
                        f"data/images/{d['document_id']}/"])
            rows += 1
    print(f"wrote {MANIFEST.relative_to(ROOT)}: {rows} MTGE/AGMT documents")


def pct(n, d):
    return round(100 * n / d, 1) if d else None


def append_run_log(stats: dict):
    try:
        log = json.loads(RUN_LOG.read_text())
    except FileNotFoundError:
        log = []
    log.append(stats)
    RUN_LOG.write_text(json.dumps(log[-200:], indent=1))


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="date_from")
    ap.add_argument("--to", dest="date_to")
    ap.add_argument("--no-claude", action="store_true", help="OCR + rules only; leftovers go to needs review")
    ap.add_argument("--force-ocr", action="store_true", help="re-run rules on documents already processed (OCR stays cached)")
    ap.add_argument("--manifest", action="store_true")
    ap.add_argument("--apply-only", action="store_true")
    args = ap.parse_args(argv)
    cap = int(os.environ.get("MAX_CLAUDE_DOCS_PER_RUN", "50"))

    import pull
    txns = pull.load_existing()
    source = images.get_source()
    records = load_extractions()
    if args.manifest:
        write_manifest(txns, args.date_from, args.date_to, source, records)
        return
    if args.apply_only:
        pull.finalize_and_save(txns)
        return

    t0 = time.time()
    cache = rules.load_nmls()
    known = rules.known_names(cache, extra=sorted({r["result"]["lender_name"] for r in records.values()
                                                   if r.get("verification", {}).get("lender") == "verified"}))
    stats = {"started_at": _now(), "image_source": source.name, "window": [args.date_from, args.date_to],
             "documents_processed": 0, "pages_ocred": 0, "pages_from_cache": 0, "skipped_no_images": 0,
             "solved_by_rules": 0, "lender_found_by_rules": 0, "verified": 0, "sent_to_claude": 0,
             "claude_results_collected": 0, "solved_by_claude": 0, "over_cap": 0, "ocr_errors": 0,
             "tokens": {}, "cost_usd": 0.0}
    client = None
    use_claude = not args.no_claude and bool(os.environ.get("ANTHROPIC_API_KEY"))
    if not args.no_claude and not use_claude:
        print("ANTHROPIC_API_KEY not set: running OCR + rules only")
    if use_claude:
        import anthropic
        client = anthropic.Anthropic()

    # Results of batches submitted on earlier runs.
    if client:
        for item in CB.collect(client):
            rec = records.get(item["document_id"])
            if not rec:
                continue
            apply_claude(rec, item, cache, known)
            save_record(rec)
            stats["claude_results_collected"] += 1
            stats["solved_by_claude"] += rec["status"] == "done"
            tk = stats["tokens"].setdefault(item["model"], {"input_tokens": 0, "output_tokens": 0,
                                                            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})
            for k in tk:
                tk[k] += item["usage"].get(k, 0)
            stats["cost_usd"] += item["cost_usd"]

    # Stage 1+2 for documents never processed.
    docs, lender_hint = {}, {}
    for t, d in lien_docs(txns, args.date_from, args.date_to):
        docs[d["document_id"]] = d
        lender_hint[d["document_id"]] = [t["lender_raw"]] if t.get("lender_raw") else []
    todo = []
    for doc_id, d in sorted(docs.items(), key=lambda kv: (kv[1]["recorded_date"], kv[0]), reverse=True):
        if doc_id in records and not args.force_ocr:
            continue
        try:
            if not source.available(doc_id):
                stats["skipped_no_images"] += 1
                continue
        except NotImplementedError as e:
            print(f"image source: {e}")
            break
        todo.append({**d, "acris_lenders": lender_hint[doc_id]})
    workers = max(1, int(os.environ.get("OCR_WORKERS", os.cpu_count() or 1)))
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # one Tesseract thread per worker process
    for doc_id, rec, new, cached, err in _run_ocr(todo, source, cache, known, workers):
        if err:  # unreadable image, tesseract failure: log and move on
            stats["ocr_errors"] += 1
            print(f"{doc_id}: OCR failed: {err}")
            continue
        if args.force_ocr and doc_id in records:
            rec["claude"] = records[doc_id].get("claude", [])
        records[doc_id] = rec
        save_record(rec)
        stats["documents_processed"] += 1
        stats["pages_ocred"] += new
        stats["pages_from_cache"] += cached
        stats["solved_by_rules"] += rec["status"] == "done"
        stats["lender_found_by_rules"] += bool(rec["result"]["lender_name"])
        stats["verified"] += rec["verification"].get("lender") == "verified"
        r = rec["result"]
        print(f"{doc_id} pages {rec['ocr']['pages_ocred']}/{rec['ocr']['pages_total']} conf {rec['ocr']['mean_conf']:>5} "
              f"{rec['status']:13} lender={r['lender_name']!r} lo={r['loan_officer_name']!r} {r['loan_officer_nmls'] or ''}"
              + (f"  why={rec['why']}" if rec["why"] else ""))

    # Stage 3: leftovers to Claude, capped.
    in_flight = {d for b in CB.load_batches().values() if not b.get("collected") for d in b["documents"]}
    send, over = select_for_claude(records, set(docs), in_flight, cap, client is not None)
    stats["over_cap"] = len(over)
    for r in over:
        r.setdefault("why", [])
        if "waiting for Claude (over per-run cap or Claude off)" not in r["why"]:
            r["why"].append("waiting for Claude (over per-run cap or Claude off)")
        save_record(r)
    by_model: dict[str, list] = {}
    for r in send:
        model = CB.FALLBACK_MODEL if r["status"] == "escalate" else CB.PRIMARY_MODEL
        doc = docs[r["document_id"]]
        try:  # images can be gone if the Actions cache was evicted; retry when they're back
            pages = {p: ocr.ocr_page(source, r["document_id"], p)[0] for p in r["ocr"]["pages_ocred"]}
            regions = CB.crops(source, r["document_id"], pages)
        except Exception as e:
            print(f"{r['document_id']}: can't build crops ({type(e).__name__}: {e}); skipped this run")
            continue
        by_model.setdefault(model, []).append((r, CB.build_request(r["document_id"], doc, model, regions, r.get("rules_result") or {})))
    for model, items in by_model.items():
        batch_id = CB.submit(client, [req for _, req in items], model)
        for r, _ in items:
            r["status"] = "claude_pending"
            r["claude"].append({"batch_id": batch_id, "model": model, "submitted_at": _now()})
            r["why"] = [w for w in r.get("why", []) if not w.startswith("waiting for Claude")]
            save_record(r)
        stats["sent_to_claude"] += len(items)
        print(f"submitted batch {batch_id}: {len(items)} documents to {model}")

    n = stats["documents_processed"]
    stats.update(cost_usd=round(stats["cost_usd"], 4), seconds=round(time.time() - t0),
                 solved_by_rules_pct=pct(stats["solved_by_rules"], n),
                 lender_found_by_rules_pct=pct(stats["lender_found_by_rules"], n),
                 verified_pct=pct(stats["verified"], n), finished_at=_now())
    all_done = [r for r in records.values() if r.get("result")]
    stats["cumulative"] = {
        "documents": len(records), "done": sum(r["status"] == "done" for r in records.values()),
        "verified": sum(r.get("verification", {}).get("lender") == "verified" for r in all_done),
        "verified_pct": pct(sum(r.get("verification", {}).get("lender") == "verified" for r in all_done), len(records)),
        "claude_pending": sum(r["status"] == "claude_pending" for r in records.values()),
        "needs_review": sum(r["status"] not in ("done", "claude_pending") for r in records.values()),
        "claude_cost_usd": round(sum(a.get("cost_usd", 0) for r in records.values() for a in r.get("claude", [])), 4),
    }
    append_run_log(stats)
    pull.finalize_and_save(txns, extra_meta={"last_extract_run": stats})
    print("\n" + json.dumps({k: v for k, v in stats.items() if k != "tokens"}, indent=1))


if __name__ == "__main__":
    main()
