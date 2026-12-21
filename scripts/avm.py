"""Estimated value, current balance and LTV for every stored loan -> data/avm.json.

Value, best source first:
  1. the purchase price, when the loan is a purchase (or an earlier purchase of the same property
     is in the data);
  2. NYC Department of Finance market value, scaled by the median sale price / Finance value
     ratio of this data's own purchases in that borough, (property valuation roll, dataset 8y4t-faws) for
     1-3 family homes (tax class 1) in Brooklyn and Staten Island. Finance values condos, co-ops
     and apartment buildings on rental income, far below sale value, so those get no estimate.
No free automated-valuation feed (Zillow and the like) allows this use, so other loans get none.

Balance: the original amount paid down on a standard schedule when the rate and term are known,
otherwise the original amount (a HELOC shows its full line).
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path

import acris

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "avm.json"
CACHE = ROOT / "data" / "dof_values.json"
DOF = "8y4t-faws"
REFRESH_DAYS = 180


def load_rows() -> list[dict]:
    rows = json.loads((ROOT / "data/transactions.json").read_text())["transactions"]
    try:
        rows += json.loads((ROOT / "data/county.json").read_text())["transactions"]
    except FileNotFoundError:
        pass
    return rows


def prop_key(t: dict) -> str | None:
    unit = re.sub(r"[^A-Z0-9]", "", str(t.get("unit") or "").upper())
    if t.get("bbl"):   # a co-op's BBL is the whole building, so the unit is part of the key
        return str(t["bbl"]) + ("|" + unit if unit else "")
    a = re.sub(r"[^A-Z0-9 ]", "", (t.get("address") or "").upper()).strip()
    return f"{t.get('county', '')}|{a}" if a else None


def dof_values(bbls: set[str]) -> dict:
    try:
        cache = json.loads(CACHE.read_text())
    except FileNotFoundError:
        cache = {}
    today = date.today()
    todo = sorted(b for b in bbls if b not in cache
                  or (today - date.fromisoformat(cache[b]["fetched"])).days > REFRESH_DAYS)
    for i in range(0, len(todo), 40):
        part = todo[i:i + 40]
        rows = acris.query(DOF, f"parid in ({','.join(acris.quote(b) for b in part)})",
                           select="parid,year,period,curmkttot,finmkttot,curtaxclass,bldg_class", order="parid")
        best: dict[str, dict] = {}
        for r in rows:
            k = (int(r.get("year") or 0), int(r.get("period") or 0))
            if r["parid"] not in best or k > best[r["parid"]]["_k"]:
                best[r["parid"]] = {**r, "_k": k}
        for b in part:
            r = best.get(b)
            val = 0
            if r:
                val = float(r.get("finmkttot") or 0) or float(r.get("curmkttot") or 0)
            cache[b] = {"value": val, "taxclass": (r or {}).get("curtaxclass"), "bldg_class": (r or {}).get("bldg_class"),
                        "year": (r or {}).get("year"), "fetched": today.isoformat()}
    CACHE.write_text(json.dumps(cache, indent=1, sort_keys=True))
    return cache


def rate_of(t: dict) -> float | None:
    for k in ("rate", "interest_rate"):
        v = t.get(k)
        if v is None:
            continue
        m = re.search(r"\d+(?:\.\d+)?", str(v))
        if m and 0.5 < float(m.group()) < 20:
            return float(m.group())
    return None


def balance(t: dict) -> tuple[float | None, str]:
    amt = t.get("loan_amount")
    if not amt:
        return None, ""
    if t.get("purpose", "").startswith("HELOC"):
        return amt, "full credit line (actual balance not public)"
    r, n = rate_of(t), t.get("term_years")
    start = t.get("closing_date") or t.get("recorded_date")
    if not (r and n and start):
        return amt, "original amount (rate or term not read, so no pay-down applied)"
    try:
        months = (date.today() - date.fromisoformat(start[:10])).days // 30
    except ValueError:
        return amt, "original amount"
    i, total = r / 1200, int(float(n) * 12)
    months = max(0, min(months, total))
    bal = amt * ((1 + i) ** total - (1 + i) ** months) / ((1 + i) ** total - 1)
    return round(bal), f"original {amt:,.0f} paid down {months} months at {r}% over {n} years"


def main() -> int:
    rows = load_rows()
    bbls = {str(t["bbl"]) for t in rows if t.get("bbl") and re.fullmatch(r"[1-5]\d{9}", str(t["bbl"]))}
    try:
        dof = dof_values(bbls)
    except Exception as e:  # noqa: BLE001 - estimates from purchase prices still work
        print(f"Finance values skipped ({e})")
        dof = {}
    buys: dict[str, list] = {}
    for t in rows:
        if t.get("price") and t.get("purpose") == "Purchase":
            k = prop_key(t)
            if k:
                buys.setdefault(k, []).append((t.get("closing_date") or t.get("recorded_date") or "", t["price"]))
    # How far Finance values sit below real prices: median of sale price / Finance value over this
    # year's purchases of 1-3 family homes, per borough. Thousands of real sales, not a handful.
    ratios: dict[str, list] = {}
    for t in rows:
        v = dof.get(str(t.get("bbl") or ""))
        if (t.get("price") and t.get("purpose") == "Purchase" and not t.get("is_coop") and v and v["value"] > 0
                and str(v.get("taxclass") or "").startswith("1")):
            q = t["price"] / v["value"]
            if 0.3 <= q <= 5:
                ratios.setdefault(str(t["bbl"])[0], []).append(q)
    factor = {b: sorted(q)[len(q) // 2] for b, q in ratios.items() if len(q) >= 30}
    for b, q in ratios.items():
        print(f"borough {b}: sale price / Finance value, median {factor.get(b, 'n/a')} over {len(q)} sales")
    out = {}
    for t in rows:
        val, src = None, None
        k = prop_key(t)
        if t.get("price") and t.get("purpose") == "Purchase":
            val, src = t["price"], "purchase price"
        elif k in buys and any(d <= (t.get("closing_date") or t.get("recorded_date") or "9999") for d, _ in buys[k]):
            # the latest purchase on or before this loan (a later sale says nothing about this loan's value)
            when = t.get("closing_date") or t.get("recorded_date") or "9999"
            d, p = max(x for x in buys[k] if x[0] <= when)
            val, src = p, f"bought for this price on {d}"
        else:
            v = None if t.get("is_coop") else dof.get(str(t.get("bbl") or ""))
            if v and v["value"] > 0 and str(v.get("taxclass") or "").startswith("1"):
                f = factor.get(str(t["bbl"])[0])
                if f:
                    val = round(v["value"] * f, -3)
                    src = f"NYC Finance value FY{v['year']} x {f:.2f} (how recent sales compare to Finance values)"
                else:
                    val, src = v["value"], f"NYC Finance market value, FY{v['year']} (often below sale prices)"
        bal, note = balance(t)
        if not (val or bal):
            continue
        out[t["document_id"]] = {"value": val, "value_source": src, "balance": bal, "balance_note": note,
                                 "ltv": round(bal / val, 3) if val and bal else None}
    OUT.write_text(json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "loans": out}))
    print(f"estimated LTV for {sum(1 for v in out.values() if v['ltv'])} of {len(rows)} loans")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
