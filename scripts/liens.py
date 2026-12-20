"""What happened to each stored mortgage after it was recorded: assigned (sold / transferred) or
satisfied (paid off). ACRIS links a later document to the mortgage it acts on in the References
dataset; assignment parties come from Parties (1 = assignor, 2 = assignee). -> data/liens.json

Each run re-checks mortgages recorded in the last 120 days and any never checked; on Sundays all.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import acris

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "liens.json"
REFS = "pwkr-dpni"
CRFN = ROOT / "data" / "crfn.json"
TYPES = {"ASST": "assigned", "ASPM": "assigned", "SAT": "paid off", "PSAT": "partly paid off"}


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def main() -> int:
    txns = json.loads((ROOT / "data/transactions.json").read_text())["transactions"]
    docs = {d["document_id"]: d.get("recorded_date") or t.get("recorded_date") or ""
            for t in txns for d in t.get("documents") or [] if d.get("doc_type") in ("MTGE", "AGMT")}
    try:
        cache = json.loads(OUT.read_text())
    except FileNotFoundError:
        cache = {}
    today = date.today()
    recent = (today - timedelta(days=120)).isoformat()
    todo = [d for d, rec in docs.items() if d not in cache or rec >= recent or today.weekday() == 6]
    log(f"checking {len(todo)} of {len(docs)} mortgages for assignments and payoffs")
    # Later documents point at a mortgage by its document ID or, more often, its CRFN (city register file number).
    try:
        crfn = json.loads(CRFN.read_text())
    except FileNotFoundError:
        crfn = {}
    missing = [d for d in todo if d not in crfn]
    for part in acris.chunks(sorted(missing), acris.BATCH_SIZE):
        for m in acris.query(acris.MASTER, acris.in_clause("document_id", part), select="document_id,crfn"):
            if m.get("crfn"):
                crfn[m["document_id"]] = m["crfn"]
    CRFN.write_text(json.dumps(crfn, separators=(",", ":"), sort_keys=True))
    by_crfn = {crfn[d]: d for d in todo if d in crfn}
    refs: dict[str, set] = {}
    for part in acris.chunks(sorted(todo), acris.BATCH_SIZE):
        for r in acris.query(REFS, acris.in_clause("reference_by_doc_id", part), select="document_id,reference_by_doc_id"):
            if r.get("reference_by_doc_id") in docs and r["document_id"] != r["reference_by_doc_id"]:
                refs.setdefault(r["document_id"], set()).add(r["reference_by_doc_id"])
    for part in acris.chunks(sorted(by_crfn), acris.BATCH_SIZE):
        for r in acris.query(REFS, acris.in_clause("reference_by_crfn_", part), select="document_id,reference_by_crfn_"):
            mtg = by_crfn.get(r.get("reference_by_crfn_"))
            if mtg and r["document_id"] != mtg:
                refs.setdefault(r["document_id"], set()).add(mtg)
    master = {}
    for part in acris.chunks(sorted(refs), acris.BATCH_SIZE):
        for m in acris.query(acris.MASTER, acris.in_clause("document_id", part),
                             select="document_id,doc_type,recorded_datetime,document_date"):
            if m.get("doc_type") in TYPES:
                master[m["document_id"]] = m
    parties: dict[str, dict] = {}
    asst = [d for d, m in master.items() if TYPES[m["doc_type"]] == "assigned"]
    for part in acris.chunks(sorted(asst), acris.BATCH_SIZE):
        for p in acris.query(acris.PARTIES, acris.in_clause("document_id", part), select="document_id,party_type,name"):
            role = {"1": "from", "2": "to"}.get(str(p.get("party_type")))
            if role:
                parties.setdefault(p["document_id"], {}).setdefault(role, []).append(p["name"].strip())
    for d in todo:
        cache[d] = {"checked": today.isoformat(), "events": []}
    for ref_doc, m in master.items():
        for mtg in refs.get(ref_doc, ()):
            ev = {"doc": ref_doc, "type": TYPES[m["doc_type"]], "date": (m.get("recorded_datetime") or "")[:10]}
            if ref_doc in parties:
                ev["to"] = "; ".join(parties[ref_doc].get("to", []))
                ev["from"] = "; ".join(parties[ref_doc].get("from", []))
            cache.setdefault(mtg, {"checked": today.isoformat(), "events": []})["events"].append(ev)
    for v in cache.values():
        v["events"] = sorted({e["doc"]: e for e in v["events"]}.values(), key=lambda e: e["date"])
    OUT.write_text(json.dumps(cache, separators=(",", ":"), sort_keys=True))
    n_a = sum(1 for v in cache.values() if any(e["type"] == "assigned" for e in v["events"]))
    n_p = sum(1 for v in cache.values() if any(e["type"] == "paid off" for e in v["events"]))
    log(f"{n_a} mortgages assigned, {n_p} paid off ({acris.request_count()} API requests)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
