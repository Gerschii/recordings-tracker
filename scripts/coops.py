"""Brooklyn co-op loans and purchases from ACRIS.

Co-op apartments are shares, not real property, so ACRIS records them differently:
  - The loan is an "Initial Co-op UCC1" (doc type INIC) in the Personal Property datasets.
    The debtor (party 1) is the borrower, the secured party (party 2) is the lender. A UCC1
    carries no loan amount, so co-op loans have no amount.
  - The sale is an RPTT / RPTT&RET (transfer tax return) in the Real Property datasets, with the
    sale price as its amount. Grantor (party 1) is the seller, grantee (party 2) the buyer.

A co-op loan is a purchase when an RPTT for the same building and apartment is recorded from
SALE_BEFORE_DAYS before the UCC1 to SALE_AFTER_DAYS after it (up to a year before when the buyer
has the borrower's name; without an apartment number, the names must match). Otherwise it is a
co-op refinance.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

import acris
import classify as C
import lenders

PP_MASTER = "sv7x-dduq"
PP_LEGALS = "uqqa-hym2"
PP_PARTIES = "nbbg-wtuz"
LOAN_TYPES = ("INIC",)               # Initial Co-op UCC1
SALE_TYPES = ("RPTT", "RPTT&RET")    # NYC transfer tax return (with or without the NYS one)
SALE_BEFORE_DAYS = 150   # a sale recorded up to this long before the UCC1 (any time within a year if the buyer is the borrower)
SALE_AFTER_DAYS = 30     # ... or shortly after it
LOTS_PER_QUERY = 15


def unit_key(u: str | None) -> str:
    s = re.sub(r"\b(APT|APARTMENT|UNIT|NO|PH|#)\b", "", (u or "").upper())
    s = re.sub(r"[^A-Z0-9]", "", s)
    return s.lstrip("0")


def name_tokens(names) -> set[str]:
    out = set()
    for n in names:
        out |= {w for w in re.sub(r"[^A-Z ]", " ", n.upper()).split() if len(w) > 2}
    return out


def _parties(dataset: str, ids) -> dict[str, list]:
    out: dict[str, list] = {}
    for r in acris.by_document_ids(dataset, ids, select="document_id,party_type,name"):
        if r.get("name"):
            out.setdefault(r["document_id"], []).append({"type": r.get("party_type"), "name": r["name"].strip()})
    return out


def fetch_sales(lots: set[tuple[int, int]], since: str) -> list[dict]:
    """Co-op sales (RPTT) on the given Brooklyn building lots, with document ids from `since` on."""
    if not lots:
        return []
    legals: dict[str, list] = {}
    for group in acris.chunks(sorted(lots), LOTS_PER_QUERY):
        ors = " OR ".join(f"(block={b} AND lot={lt})" for b, lt in group)
        for r in acris.query(acris.LEGALS, f"borough=3 AND ({ors}) AND document_id >= '{since.replace('-', '')}'",
                             select="document_id,block,lot,unit"):
            legals.setdefault(r["document_id"], []).append(r)
    rows = acris.by_document_ids(acris.MASTER, legals, extra_where=acris.in_clause("doc_type", SALE_TYPES),
                                 select="document_id,doc_type,document_date,document_amt,recorded_datetime")
    parties = _parties(acris.PARTIES, [r["document_id"] for r in rows])
    sales = []
    for r in rows:
        ps = parties.get(r["document_id"], [])
        for lg in legals[r["document_id"]]:
            sales.append({
                "document_id": r["document_id"], "doc_type": r["doc_type"],
                "amount": float(r.get("document_amt") or 0),
                "document_date": (r.get("document_date") or "")[:10] or None,
                "recorded_date": r["recorded_datetime"][:10],
                "block": int(lg["block"]), "lot": int(lg["lot"]), "unit": unit_key(lg.get("unit")),
                "buyers": list(dict.fromkeys(p["name"] for p in ps if p["type"] == "2")),
                "sellers": list(dict.fromkeys(p["name"] for p in ps if p["type"] == "1")),
            })
    return sales


def match_sale(loan: dict, sales: list[dict]) -> dict | None:
    """The co-op sale behind a UCC1. Co-op UCC1s are often filed weeks or months after closing."""
    rec = date.fromisoformat(loan["recorded_date"])
    names = name_tokens(loan["borrowers"])
    best = None
    for s in sales:
        if (s["block"], s["lot"]) != (loan["block"], loan["lot"]):
            continue
        days = (rec - date.fromisoformat(s["recorded_date"])).days   # > 0: sale recorded before the loan
        if days < -SALE_AFTER_DAYS:
            continue
        same_name = bool(names & name_tokens(s["buyers"]))
        if loan["unit_key"] and s["unit"]:
            # a $0 transfer long before the loan is a gift or trust transfer, not the purchase
            ok = loan["unit_key"] == s["unit"] and (
                days <= SALE_BEFORE_DAYS or (same_name and days <= 365 and s["amount"] >= C.NOMINAL_DEED_AMOUNT))
        else:
            ok = same_name and days <= SALE_BEFORE_DAYS
        if ok and (best is None or abs(days) < best[0]):
            best = (abs(days), s)
    return best[1] if best else None


def classify_coop(txn: dict, sales: list[dict]) -> None:
    sale = match_sale({**txn, "unit_key": unit_key(txn["unit"])}, sales)
    if sale:
        txn.update(purpose=C.PURCHASE, price=sale["amount"] or None, deed_document_id=sale["document_id"],
                   closing_date=sale["document_date"], buyers=sale["buyers"], sellers=sale["sellers"],
                   buyers_deed=sale["document_id"],
                   purpose_note=f"co-op: transfer tax return (RPTT) for the same apartment recorded {sale['recorded_date']}")
    else:
        for k in ("buyers", "sellers", "buyers_deed"):
            txn.pop(k, None)
        txn.update(purpose=C.COOP_REFI, price=None, deed_document_id=None, closing_date=None,
                   purpose_note="co-op: no sale (RPTT) found for this apartment")


def recheck(txns: list[dict], log=print) -> int:
    """Re-match stored co-op refis: the sale's RPTT can be recorded after the UCC1."""
    if not txns:
        return 0
    first = min(t["recorded_date"] for t in txns)
    sales = fetch_sales({(t["block"], t["lot"]) for t in txns},
                        (date.fromisoformat(first) - timedelta(days=365)).isoformat())
    changed = 0
    for t in txns:
        before = t["purpose"]
        classify_coop(t, sales)
        changed += t["purpose"] != before
    log(f"co-ops: rechecked {len(txns)} co-op refis, {changed} now purchases")
    return changed


def fetch_coops(since: str, log=print, until: str | None = None) -> list[dict]:
    """Co-op loan transactions recorded since a date, classified purchase / co-op refi."""
    upto = f" AND recorded_datetime <= '{until}T23:59:59'" if until else ""
    rows = acris.query(PP_MASTER, f"{acris.in_clause('doc_type', LOAN_TYPES)} AND recorded_datetime >= '{since}T00:00:00'{upto}",
                       select="document_id,doc_type,document_amt,recorded_datetime")
    legals: dict[str, list] = {}
    for r in acris.by_document_ids(PP_LEGALS, [r["document_id"] for r in rows], extra_where="borough=3",
                                   select="document_id,block,lot,street_number,street_name,addr_unit,property_type"):
        legals.setdefault(r["document_id"], []).append(r)
    rows = [r for r in rows if r["document_id"] in legals]
    log(f"co-ops: {len(rows)} Brooklyn co-op UCC1 loans recorded since {since}")
    if not rows:
        return []
    parties = _parties(PP_PARTIES, [r["document_id"] for r in rows])
    first = min(r["recorded_datetime"][:10] for r in rows)
    lots = {(int(lg["block"]), int(lg["lot"])) for r in rows for lg in legals[r["document_id"]]}
    sales = fetch_sales(lots, (date.fromisoformat(first) - timedelta(days=365)).isoformat())
    log(f"co-ops: {len(sales)} co-op sales (RPTT) on those buildings to match against")

    txns = []
    for r in rows:
        lg = sorted(legals[r["document_id"]], key=lambda x: (int(x["block"]), int(x["lot"])))[0]
        ps = parties.get(r["document_id"], [])
        lender_raw, mers = None, False
        for p in ps:
            if p["type"] != "2":
                continue
            if lenders.is_mers(p["name"]):
                mers = True
            elif lender_raw is None:
                lender_raw = p["name"]
        rec = r["recorded_datetime"][:10]
        addr = " ".join(x for x in (lg.get("street_number"), lg.get("street_name")) if x).strip()
        b = f"3{int(lg['block']):05d}{int(lg['lot']):04d}"
        txn = {
            "document_id": r["document_id"], "bbl": b, "block": int(lg["block"]), "lot": int(lg["lot"]),
            "bbls": [b], "address": addr or None, "unit": lg.get("addr_unit") or None,
            "property_type": lg.get("property_type"), "closing_date": None, "recorded_date": rec,
            "is_coop": True, "is_cema": False, "loan_amount": 0.0, "new_money": 0.0,
            "documents": [{"document_id": r["document_id"], "doc_type": r["doc_type"], "amount": 0.0,
                           "document_date": None, "recorded_date": rec}],
            "lender_raw": lender_raw, "mers": mers,
            "borrowers": list(dict.fromkeys(p["name"] for p in ps if p["type"] == "1")),
            "prior_lien": None,
        }
        classify_coop(txn, sales)
        txns.append(txn)
    return txns
