"""Pure transaction-building and loan-purpose logic (no network), so it can be unit tested."""
from __future__ import annotations

from datetime import date

LIEN_TYPES = ("MTGE", "AGMT")
DEED_TYPES = ("DEED",)
SAT_TYPES = ("SAT",)

PURCHASE_DEED_DAYS = 30      # a DEED this close to the loan on the same lot => purchase
CASHOUT_CEMA_GAP = 0.15      # CEMA gap > 15% of prior lien => cash-out CEMA
CASHOUT_REFI_RATIO = 1.10    # new loan > 110% of satisfied prior => cash-out refi
MOD_DOC_AGE_DAYS = 365       # document dated > 1 year before recording => modification
NOMINAL_DEED_AMOUNT = 1000   # $0/$10 transfers: still a DEED, but not a usable sale price

PURCHASE = "Purchase"
CASHOUT_FREE_CLEAR = "Cash-out (free & clear)"
CASHOUT_CEMA = "Cash-out CEMA"
RATE_TERM_CEMA = "Rate/term CEMA"
CASHOUT_REFI = "Cash-out refi"
RATE_TERM_REFI = "Rate/term refi"
HELOC = "HELOC / 2nd lien"
MODIFICATION = "Modification"
PURPOSES = [PURCHASE, RATE_TERM_REFI, CASHOUT_REFI, RATE_TERM_CEMA, CASHOUT_CEMA,
            CASHOUT_FREE_CLEAR, HELOC, MODIFICATION]


def d(s: str | None) -> date | None:
    return date.fromisoformat(s[:10]) if s else None


def days_between(a: str, b: str) -> int:
    return (d(b) - d(a)).days


def has_cents(amount: float) -> bool:
    return round(amount * 100) % 100 != 0


# ---------------------------------------------------------------- grouping

def group_transactions(lien_docs: list[dict]) -> list[list[dict]]:
    """Union MTGE/AGMT docs that share any Brooklyn block-lot on the same recorded date.

    Each doc: {document_id, doc_type, amount, document_date, recorded_date, bbls: [...]}.
    """
    parent: dict[str, str] = {}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner: dict[tuple, str] = {}
    for doc in lien_docs:
        parent.setdefault(doc["document_id"], doc["document_id"])
        for bbl in doc["bbls"]:
            k = (bbl, doc["recorded_date"])
            if k in owner:
                parent[find(doc["document_id"])] = find(owner[k])
            else:
                owner[k] = doc["document_id"]
    groups: dict[str, list[dict]] = {}
    for doc in lien_docs:
        groups.setdefault(find(doc["document_id"]), []).append(doc)
    return [sorted(g, key=lambda x: x["document_id"]) for g in groups.values()]


def summarize_amounts(docs: list[dict]) -> dict:
    """Loan amount / new money for one grouped transaction."""
    agmts = [x for x in docs if x["doc_type"] == "AGMT"]
    mtges = [x for x in docs if x["doc_type"] == "MTGE"]
    mtge_total = sum(x["amount"] for x in mtges)
    agmt_max = max((x["amount"] for x in agmts), default=0.0)
    is_cema = bool(agmts) and agmt_max > 0
    if is_cema:
        primary = max(agmts, key=lambda x: x["amount"])
        loan = agmt_max
        new_money = mtge_total  # the gap mortgage
    else:
        pool = mtges or agmts
        primary = max(pool, key=lambda x: (x["amount"], x["document_id"]))
        loan = mtge_total if mtges else agmt_max
        new_money = loan
    return {"primary": primary, "is_cema": is_cema, "loan_amount": loan, "new_money": new_money,
            "has_gap_mortgage": is_cema and bool(mtges)}


# ---------------------------------------------------------------- purpose

def modification_reason(docs: list[dict], amounts: dict) -> str | None:
    # A CEMA is a refinance (consolidation, extension and modification agreement), never a
    # plain modification: its AGMT often carries cents and can be dated long before recording.
    if amounts["is_cema"]:
        return None
    for x in docs:
        if x["document_date"] and days_between(x["document_date"], x["recorded_date"]) > MOD_DOC_AGE_DAYS:
            return f"document dated {x['document_date']}, recorded {x['recorded_date']}"
    # CEMA consolidated amounts routinely carry cents (unpaid principal + gap), so the
    # cents rule only applies to stand-alone instruments.
    if not amounts["has_gap_mortgage"] and has_cents(amounts["loan_amount"]):
        return f"loan amount has cents ({amounts['loan_amount']:.2f})"
    if amounts["loan_amount"] == 0:
        return "zero-amount instrument"
    return None


def find_purchase_deed(recorded_date: str, deeds: list[dict]) -> dict | None:
    """Closest DEED on the lot recorded within PURCHASE_DEED_DAYS of the loan (either side)."""
    best = None
    for deed in deeds:
        gap = abs(days_between(deed["recorded_date"], recorded_date))
        if gap <= PURCHASE_DEED_DAYS and (best is None or gap < best[0]):
            best = (gap, deed)
    return best[1] if best else None


def prior_lien(recorded_date: str, history: list[dict], exclude_ids: set[str]) -> tuple[dict | None, dict | None]:
    """(last deed before the loan, most recent MTGE/AGMT after that deed and before the loan)."""
    before = [h for h in history if h["document_id"] not in exclude_ids and h["recorded_date"] < recorded_date]
    deeds = [h for h in before if h["doc_type"] in DEED_TYPES]
    last_deed = max(deeds, key=lambda h: (h["recorded_date"], h["document_id"]), default=None)
    floor = last_deed["recorded_date"] if last_deed else ""
    liens = [h for h in before if h["doc_type"] in LIEN_TYPES and h["recorded_date"] >= floor and h["amount"] > 0]
    prior = max(liens, key=lambda h: (h["recorded_date"], h["document_id"]), default=None)
    return last_deed, prior


def is_satisfied(prior: dict, history: list[dict]) -> bool:
    return any(h["doc_type"] in SAT_TYPES and h["recorded_date"] >= prior["recorded_date"] for h in history)


def classify(docs: list[dict], amounts: dict, window_deeds: list[dict], history: list[dict] | None) -> dict:
    """Return {purpose, price, prior_lien, purpose_note, needs_history}.

    window_deeds: DEEDs on the same block-lot(s) found in this run's window.
    history: all MTGE/AGMT/SAT/DEED docs ever recorded on the lot(s) (None if not fetched yet).
    """
    rec = docs[0]["recorded_date"]
    ids = {x["document_id"] for x in docs}
    mod = modification_reason(docs, amounts)
    out = {"purpose": None, "price": None, "prior_lien": None, "purpose_note": None,
           "deed_document_id": None, "needs_history": False}

    deed = find_purchase_deed(rec, window_deeds)
    if deed is None and history is not None:
        deed = find_purchase_deed(rec, [h for h in history if h["doc_type"] in DEED_TYPES
                                        and h["document_id"] not in ids])
    if deed is not None and not mod:
        nominal = deed["amount"] < NOMINAL_DEED_AMOUNT
        out.update(purpose=PURCHASE, price=None if nominal else deed["amount"],
                   deed_document_id=deed["document_id"],
                   purpose_note=f"nominal-consideration DEED (${deed['amount']:,.0f}) on same block-lot" if nominal
                   else "DEED recorded on same block-lot")
        return out
    if mod:
        out.update(purpose=MODIFICATION, purpose_note=mod)
        return out
    if history is None:
        out["needs_history"] = True
        return out

    _, prior = prior_lien(rec, history, ids)
    if prior is None:
        out.update(purpose=CASHOUT_FREE_CLEAR, purpose_note="no prior lien since last deed")
        return out

    satisfied = is_satisfied(prior, history)
    out["prior_lien"] = {"document_id": prior["document_id"], "doc_type": prior["doc_type"],
                         "amount": prior["amount"], "recorded_date": prior["recorded_date"],
                         "satisfied": satisfied}
    p_amt = prior["amount"]
    if amounts["is_cema"]:
        gap = amounts["new_money"]
        if gap > CASHOUT_CEMA_GAP * p_amt:
            out.update(purpose=CASHOUT_CEMA, purpose_note=f"gap {gap:,.0f} > 15% of prior {p_amt:,.0f}")
        else:
            out.update(purpose=RATE_TERM_CEMA, purpose_note=f"gap {gap:,.0f} <= 15% of prior {p_amt:,.0f}")
        return out

    new = amounts["loan_amount"]
    if not satisfied and new < p_amt:
        out.update(purpose=HELOC, purpose_note=f"prior {p_amt:,.0f} still open, new loan smaller")
        return out
    ratio_note = f"new {new:,.0f} vs prior {p_amt:,.0f}" + ("" if satisfied else " (prior SAT not yet recorded)")
    if new > CASHOUT_REFI_RATIO * p_amt:
        out.update(purpose=CASHOUT_REFI, purpose_note=ratio_note + " > 110%")
    else:
        out.update(purpose=RATE_TERM_REFI, purpose_note=ratio_note + " <= 110%")
    return out
