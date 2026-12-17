#!/usr/bin/env python3
"""Daily pull of recorded Brooklyn mortgages from NYC ACRIS open data.

    python scripts/pull.py                 # incremental: last stored recorded date - 7 days
    python scripts/pull.py --since 2026-10-01
    python scripts/pull.py --days 60       # first run window when no data exists yet

Writes data/transactions.json, data/transactions.db (SQLite), data/geocache.json.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import acris  # noqa: E402
import classify as C  # noqa: E402
import coops  # noqa: E402
import geocode  # noqa: E402
import lenders  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
JSON_FILE = DATA / "transactions.json"
DB_FILE = DATA / "transactions.db"
REVIEW_FILE = DATA / "needs_review.csv"

BROOKLYN = 3
WINDOW_TYPES = C.LIEN_TYPES + C.SAT_TYPES + C.DEED_TYPES
LOOKBACK_DAYS = 7          # re-pull overlap; the feed lags ~2 weeks and backfills
RECHECK_DAYS = 60          # re-run purpose for recent loans whose prior lien wasn't satisfied yet
HISTORY_LOTS_PER_QUERY = 15


def log(*a):
    print(f"[{datetime.now():%H:%M:%S}]", *a, flush=True)


def bbl(block, lot) -> str:
    return f"{BROOKLYN}{int(block):05d}{int(lot):04d}"


def to_doc(m: dict) -> dict:
    return {
        "document_id": m["document_id"],
        "doc_type": m["doc_type"],
        "amount": float(m.get("document_amt") or 0),
        "document_date": (m.get("document_date") or "")[:10] or None,
        "recorded_date": m["recorded_datetime"][:10],
    }


# ---------------------------------------------------------------- fetch

def fetch_window(since: str, until: str | None = None) -> tuple[dict, dict]:
    where = f"{acris.in_clause('doc_type', WINDOW_TYPES)} AND recorded_datetime >= '{since}T00:00:00'"
    if until:
        where += f" AND recorded_datetime <= '{until}T23:59:59'"
    master = acris.query(acris.MASTER, where,
                         select="document_id,doc_type,document_date,document_amt,recorded_datetime")
    log(f"master: {len(master)} MTGE/AGMT/SAT/DEED docs recorded since {since}")
    docs = {m["document_id"]: to_doc(m) for m in master}

    legals: dict[str, list] = {}
    rows = acris.by_document_ids(acris.LEGALS, docs, extra_where=f"borough={BROOKLYN}",
                                 select="document_id,borough,block,lot,street_number,street_name,unit,property_type")
    for r in rows:
        legals.setdefault(r["document_id"], []).append(r)
    log(f"legals: {len(legals)} docs have a Brooklyn lot")
    for doc_id in list(docs):
        if doc_id not in legals:
            del docs[doc_id]
            continue
        lots = sorted(legals[doc_id], key=lambda r: (int(r["block"]), int(r["lot"])))
        docs[doc_id]["legals"] = lots
        docs[doc_id]["bbls"] = list(dict.fromkeys(bbl(r["block"], r["lot"]) for r in lots))
    return docs, legals


def is_zero_agreement(txn: dict) -> bool:
    return txn["loan_amount"] == 0 and all(x["doc_type"] == "AGMT" for x in txn["documents"])


def fetch_package_types(txns: list[dict]) -> None:
    """For $0 agreements, record the doc types filed in the same package (same document_id
    apart from the last 3 digits), e.g. an ASST that shows a $0 AGMT is a CEMA."""
    for t in txns:
        if not is_zero_agreement(t) or "package_types" in t:
            continue
        types = set()
        for pre in {x["document_id"][:-3] for x in t["documents"]}:
            rows = acris.query(acris.MASTER, f"document_id between '{pre}000' and '{pre}999'", select="document_id,doc_type")
            types |= {r["doc_type"] for r in rows}
        t["package_types"] = sorted(types)


def fetch_buyers(txns: list[dict]) -> int:
    """Buyers (grantees, party 2) and sellers (grantors, party 1) from each purchase's DEED."""
    todo = [t for t in txns if t.get("deed_document_id") and t.get("buyers_deed") != t["deed_document_id"]]
    for t in txns:
        if not t.get("deed_document_id"):
            for k in ("buyers", "sellers", "buyers_deed"):
                t.pop(k, None)
    if not todo:
        return 0
    parties = fetch_parties(t["deed_document_id"] for t in todo)
    for t in todo:
        ps = parties.get(t["deed_document_id"], [])
        t["buyers"] = list(dict.fromkeys(p["name"] for p in ps if p["type"] == "2"))
        t["sellers"] = list(dict.fromkeys(p["name"] for p in ps if p["type"] == "1"))
        t["buyers_deed"] = t["deed_document_id"]
    return len(todo)


def fetch_parties(doc_ids) -> dict[str, list]:
    parties: dict[str, list] = {}
    for r in acris.by_document_ids(acris.PARTIES, doc_ids, select="document_id,party_type,name"):
        if r.get("name"):
            parties.setdefault(r["document_id"], []).append({"type": r.get("party_type"), "name": r["name"].strip()})
    return parties


def fetch_history(bbls: set[str]) -> dict[str, list]:
    """All MTGE/AGMT/SAT/DEED docs ever recorded on each block-lot."""
    if not bbls:
        return {}
    lot_docs: dict[str, set] = {}
    for group in acris.chunks(sorted(bbls), HISTORY_LOTS_PER_QUERY):
        ors = " OR ".join(f"(block={int(b[1:6])} AND lot={int(b[6:])})" for b in group)
        for r in acris.query(acris.LEGALS, f"borough={BROOKLYN} AND ({ors})", select="document_id,block,lot"):
            lot_docs.setdefault(bbl(r["block"], r["lot"]), set()).add(r["document_id"])
    all_ids = set().union(*lot_docs.values()) if lot_docs else set()
    master = acris.by_document_ids(acris.MASTER, all_ids, extra_where=acris.in_clause("doc_type", WINDOW_TYPES),
                                   select="document_id,doc_type,document_date,document_amt,recorded_datetime")
    by_id = {m["document_id"]: to_doc(m) for m in master}
    hist = {b: sorted((by_id[i] for i in ids if i in by_id), key=lambda x: (x["recorded_date"], x["document_id"]))
            for b, ids in lot_docs.items()}
    log(f"history: {len(bbls)} lots, {len(all_ids)} docs scanned, {len(by_id)} liens/deeds/sats")
    return hist


# ---------------------------------------------------------------- build

def lender_info(docs: list[dict], primary: dict, parties: dict) -> dict:
    ordered = [primary] + [x for x in docs if x is not primary]
    mers = False
    lender_raw = None
    for x in ordered:
        for p in parties.get(x["document_id"], []):
            if p["type"] != "2":
                continue
            if lenders.is_mers(p["name"]):
                mers = True
            elif lender_raw is None:
                lender_raw = p["name"]
    borrowers = list(dict.fromkeys(p["name"] for p in parties.get(primary["document_id"], []) if p["type"] == "1"))
    return {"lender_raw": lender_raw, "mers": mers, "borrowers": borrowers}


def build_transaction(docs: list[dict], parties: dict) -> dict:
    amounts = C.summarize_amounts(docs)
    primary = amounts["primary"]
    legal = primary["legals"][0]
    addr = " ".join(x for x in (legal.get("street_number"), legal.get("street_name")) if x).strip()
    txn = {
        "document_id": primary["document_id"],
        "bbl": primary["bbls"][0],
        "block": int(legal["block"]),
        "lot": int(legal["lot"]),
        "bbls": sorted({b for x in docs for b in x["bbls"]}),
        "address": addr or None,
        "unit": legal.get("unit") or None,
        "property_type": legal.get("property_type"),
        "closing_date": primary["document_date"],
        "recorded_date": primary["recorded_date"],
        "is_cema": amounts["is_cema"],
        "loan_amount": amounts["loan_amount"],
        "new_money": amounts["new_money"],
        "documents": [{k: x[k] for k in ("document_id", "doc_type", "amount", "document_date", "recorded_date")}
                      for x in docs],
        **lender_info(docs, primary, parties),
    }
    return txn


def apply_purpose(txn: dict, window_deeds: list[dict], history: list[dict] | None) -> dict:
    docs = [dict(x, bbls=txn["bbls"]) for x in txn["documents"]]
    amounts = C.summarize_amounts(docs)
    res = C.classify(docs, amounts, window_deeds, history,
                     lender_party=C.is_lender_party(txn["mers"], txn["lender_raw"]),
                     package_types=txn.get("package_types") or ())
    txn.update(purpose=res["purpose"], purpose_note=res["purpose_note"], price=res["price"],
               deed_document_id=res["deed_document_id"], prior_lien=res["prior_lien"])
    return res


# ---------------------------------------------------------------- storage

def load_existing() -> list[dict]:
    try:
        return json.loads(JSON_FILE.read_text())["transactions"]
    except FileNotFoundError:
        return []


def upsert(existing: list[dict], new: list[dict]) -> list[dict]:
    """Upsert by document_id: a new transaction replaces any stored one sharing a document."""
    new_ids = {x["document_id"] for t in new for x in t["documents"]}
    kept = [t for t in existing if not any(x["document_id"] in new_ids for x in t["documents"])]
    return sorted(kept + new, key=lambda t: (t["recorded_date"], t["document_id"]), reverse=True)


def load_meta() -> dict:
    try:
        d = json.loads(JSON_FILE.read_text())
    except FileNotFoundError:
        return {}
    return {k: v for k, v in d.items() if k not in ("transactions", "purposes", "generated_at")}


def finalize_and_save(txns: list[dict], meta: dict | None = None, extra_meta: dict | None = None):
    """Merge cached phase-2 extractions, resolve canonical names, write JSON + SQLite + review list."""
    import entities
    import extract
    extractions = extract.load_extractions()
    entities.resolve(txns, extractions)
    import signers
    signers.attach(txns)
    import docfacts
    docfacts.attach(txns)
    meta = {**(load_meta() if meta is None else meta), **(extra_meta or {})}
    done = sum(1 for t in txns if t.get("extract_status") == "done")
    meta.update(extracted=done, verified=sum(1 for t in txns if t.get("verified")),
                needs_review=sum(1 for t in txns if t.get("review")))
    save(txns, meta, extractions)
    write_review(txns)


def write_review(txns: list[dict]):
    import csv
    rows = [t for t in txns if t.get("review")]
    with REVIEW_FILE.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["document_id", "recorded_date", "address", "unit", "loan_amount", "reasons", "lender",
                    "lender_nmls", "broker", "broker_nmls", "loan_officer", "lo_nmls", "confidence", "acris_url"])
        for t in rows:
            w.writerow([t["document_id"], t["recorded_date"], t["address"], t["unit"], t["loan_amount"],
                        " | ".join(t["review"]), t.get("lender"), t.get("lender_nmls"), t.get("broker"),
                        t.get("broker_nmls"), t.get("lo"), t.get("lo_nmls"), t.get("extract_confidence"),
                        f"https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentDetail?doc_id={t['document_id']}"])


def save(txns: list[dict], meta: dict, extractions: dict | None = None):
    DATA.mkdir(exist_ok=True)
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **meta,
               "purposes": C.PURPOSES, "transactions": txns}
    tmp = JSON_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")))
    tmp.replace(JSON_FILE)

    if DB_FILE.exists():
        DB_FILE.unlink()
    db = sqlite3.connect(DB_FILE)
    db.executescript("""
        CREATE TABLE transactions (
            document_id TEXT PRIMARY KEY, bbl TEXT, block INT, lot INT, address TEXT, unit TEXT,
            property_type TEXT, closing_date TEXT, recorded_date TEXT, purpose TEXT, purpose_note TEXT,
            is_cema INT, loan_amount REAL, new_money REAL, price REAL, lender TEXT, lender_raw TEXT,
            lender_key TEXT, mers INT, borrowers TEXT, prior_lien_id TEXT, prior_lien_amount REAL,
            prior_lien_satisfied INT, deed_document_id TEXT, lat REAL, lon REAL, geo_source TEXT,
            lender_source TEXT, lender_name TEXT, lender_nmls TEXT, broker TEXT, broker_name TEXT,
            broker_nmls TEXT, lo TEXT, lo_name TEXT, lo_nmls TEXT, extract_confidence TEXT,
            extracted_at TEXT, extract_method TEXT, extract_status TEXT, verified INT, loan_type_hint TEXT,
            interest_rate TEXT, review TEXT, buyers TEXT, sellers TEXT, is_coop INT);
        CREATE TABLE extractions (
            document_id TEXT PRIMARY KEY, status TEXT, method TEXT, lender_name TEXT, lender_nmls TEXT,
            broker_name TEXT, broker_nmls TEXT, loan_officer_name TEXT, loan_officer_nmls TEXT,
            loan_type_hint TEXT, interest_rate TEXT, confidence TEXT, verification TEXT, why TEXT,
            pages_total INT, pages_ocred TEXT, ocr_mean_conf REAL, image_source TEXT,
            claude_input_tokens INT, claude_output_tokens INT, claude_cost_usd REAL, extracted_at TEXT);
        CREATE TABLE documents (
            document_id TEXT PRIMARY KEY, transaction_id TEXT REFERENCES transactions(document_id),
            doc_type TEXT, amount REAL, document_date TEXT, recorded_date TEXT);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE INDEX ix_txn_recorded ON transactions(recorded_date);
        CREATE INDEX ix_txn_lender ON transactions(lender_key);
        CREATE INDEX ix_txn_bbl ON transactions(bbl);
    """)
    for t in txns:
        p = t.get("prior_lien") or {}
        db.execute("INSERT INTO transactions VALUES (" + ",".join("?" * 47) + ")", (
            t["document_id"], t["bbl"], t["block"], t["lot"], t["address"], t["unit"], t["property_type"],
            t["closing_date"], t["recorded_date"], t["purpose"], t["purpose_note"], int(t["is_cema"]),
            t["loan_amount"], t["new_money"], t["price"], t["lender"], t["lender_raw"], t["lender_key"],
            int(t["mers"]), "; ".join(t["borrowers"]), p.get("document_id"), p.get("amount"),
            None if not p else int(p["satisfied"]), t.get("deed_document_id"), t.get("lat"), t.get("lon"),
            t.get("geo_source"), t.get("lender_source"), t.get("lender_name"), t.get("lender_nmls"),
            t.get("broker"), t.get("broker_name"), t.get("broker_nmls"), t.get("lo"), t.get("lo_name"),
            t.get("lo_nmls"), t.get("extract_confidence"), t.get("extracted_at"), t.get("extract_method"),
            t.get("extract_status"), int(bool(t.get("verified"))), t.get("loan_type_hint"), t.get("interest_rate"), "; ".join(t.get("review") or []) or None,
            "; ".join(t.get("buyers") or []) or None, "; ".join(t.get("sellers") or []) or None, int(bool(t.get("is_coop")))))
        db.executemany("INSERT OR REPLACE INTO documents VALUES (?,?,?,?,?,?)", [
            (x["document_id"], t["document_id"], x["doc_type"], x["amount"], x["document_date"], x["recorded_date"])
            for x in t["documents"]])
    for e in (extractions or {}).values():
        r, o, cl = e.get("result") or {}, e.get("ocr") or {}, e.get("claude") or []
        u = [a.get("usage") or {} for a in cl]
        db.execute("INSERT INTO extractions VALUES (" + ",".join("?" * 22) + ")", (
            e["document_id"], e.get("status"), e.get("method"), r.get("lender_name"), r.get("lender_nmls"),
            r.get("broker_name"), r.get("broker_nmls"), r.get("loan_officer_name"), r.get("loan_officer_nmls"),
            r.get("loan_type_hint"), r.get("interest_rate_if_shown"), r.get("confidence"),
            json.dumps(e.get("verification")), "; ".join(e.get("why") or []) or None, o.get("pages_total"),
            json.dumps(o.get("pages_ocred")), o.get("mean_conf"), e.get("image_source"),
            sum(x.get("input_tokens", 0) + x.get("cache_read_input_tokens", 0) + x.get("cache_creation_input_tokens", 0) for x in u),
            sum(x.get("output_tokens", 0) for x in u), round(sum(a.get("cost_usd", 0) for a in cl), 6),
            e.get("extracted_at")))
    db.executemany("INSERT INTO meta VALUES (?,?)",
                   [(k, v if isinstance(v, str) else json.dumps(v)) for k, v in meta.items()])
    db.commit()
    db.close()


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", help="pull docs recorded on/after this date (YYYY-MM-DD)")
    ap.add_argument("--until", help="with --since: only docs recorded on/before this date (backfilling older months)")
    ap.add_argument("--days", type=int, default=45, help="window when no data is stored yet (default 45)")
    ap.add_argument("--no-geocode", action="store_true")
    args = ap.parse_args(argv)
    t0 = time.time()

    existing = load_existing()
    if args.since:
        since = args.since
    elif existing:
        last = max(t["recorded_date"] for t in existing)
        since = (date.fromisoformat(last) - timedelta(days=LOOKBACK_DAYS)).isoformat()
    else:
        since = (date.today() - timedelta(days=args.days)).isoformat()

    docs, _ = fetch_window(since, args.until)
    lien_docs = [x for x in docs.values() if x["doc_type"] in C.LIEN_TYPES]
    deeds_by_bbl: dict[str, list] = {}
    for x in docs.values():
        if x["doc_type"] in C.DEED_TYPES:
            for b in x["bbls"]:
                deeds_by_bbl.setdefault(b, []).append(x)

    parties = fetch_parties(x["document_id"] for x in lien_docs)
    log(f"parties: {sum(map(len, parties.values()))} rows for {len(lien_docs)} Brooklyn MTGE/AGMT docs")

    new = []
    pending = []
    for group in C.group_transactions(lien_docs):
        txn = build_transaction(group, parties)
        fetch_package_types([txn])
        window_deeds = [dd for b in txn["bbls"] for dd in deeds_by_bbl.get(b, [])]
        if apply_purpose(txn, window_deeds, None)["needs_history"]:
            pending.append((txn, window_deeds))
        new.append(txn)

    # Recent stored loans whose prior lien was still open may now have a SAT on record.
    cutoff = (date.today() - timedelta(days=RECHECK_DAYS)).isoformat()
    new_ids = {x["document_id"] for t in new for x in t["documents"]}
    recheck = [t for t in existing if t["recorded_date"] >= cutoff and t.get("prior_lien")
               and not t["prior_lien"]["satisfied"] and t["document_id"] not in new_ids]

    history = fetch_history({b for t, _ in pending for b in t["bbls"]} | {t["bbl"] for t in recheck})
    for txn, window_deeds in pending:
        hist = sorted({h["document_id"]: h for b in txn["bbls"] for h in history.get(b, [])}.values(),
                      key=lambda h: (h["recorded_date"], h["document_id"]))
        apply_purpose(txn, window_deeds, hist)
    changed = 0
    for t in recheck:
        before = t["purpose"]
        apply_purpose(t, [], history.get(t["bbl"], []))
        changed += t["purpose"] != before
    if recheck:
        log(f"rechecked {len(recheck)} open-prior loans, {changed} changed purpose")

    # Co-ops: Initial Co-op UCC1 loans, matched to the co-op sale's transfer tax return (RPTT).
    new += coops.fetch_coops(since, log, args.until)
    coop_ids = {x["document_id"] for t in new for x in t["documents"]}
    coops.recheck([t for t in existing if t.get("is_coop") and t["purpose"] == C.COOP_REFI
                   and t["recorded_date"] >= cutoff and t["document_id"] not in coop_ids], log)

    txns = upsert(existing, new)
    dropped = [t for t in txns if t["purpose"] == C.NOT_A_LOAN]
    txns = [t for t in txns if t["purpose"] != C.NOT_A_LOAN]
    n_buyers = fetch_buyers([t for t in txns if not t.get("is_coop")])
    if n_buyers:
        log(f"buyers: read the deed parties for {n_buyers} purchases")
    if dropped:
        log(f"dropped {len(dropped)} $0 agreements with no lender party (not loans)")

    if not args.no_geocode:
        lots = {t["bbl"]: {"block": t["block"], "lot": t["lot"], "address": t["address"]} for t in txns
                if "lat" not in t or t.get("lat") is None}
        geo = geocode.geocode(lots) if lots else {}
        for t in txns:
            g = geo.get(t["bbl"])
            if g:
                t.update(lat=g["lat"], lon=g["lon"], geo_source=g["source"])
        log(f"geocoded {len(geo)}/{len(lots)} lots (cached BBLs cost no requests)")

    meta = {"window_since": since, "last_recorded_date": max((t["recorded_date"] for t in txns), default=None),
            "new_in_run": len(new), "total": len(txns), "api_requests": acris.request_count()}
    finalize_and_save(txns, {**load_meta(), **meta})
    by_purpose: dict[str, int] = {}
    for t in new:
        by_purpose[t["purpose"]] = by_purpose.get(t["purpose"], 0) + 1
    log(f"saved {len(txns)} transactions ({len(new)} from this window) in {time.time() - t0:.0f}s, "
        f"{acris.request_count()} API requests")
    log("window purpose mix:", json.dumps(by_purpose))


if __name__ == "__main__":
    main()
