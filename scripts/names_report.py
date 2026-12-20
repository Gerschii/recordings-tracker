"""Names and dates summary for review: lender / broker / LO spellings with counts and which
companies each LO appears with, plus how many loans fall in each recorded/closing year by area."""
import collections, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
rows = json.loads((ROOT / "data/transactions.json").read_text())["transactions"]
try:
    rows += json.loads((ROOT / "data/county.json").read_text())["transactions"]
except FileNotFoundError:
    pass
out = {"names": {}, "lo_companies": {}, "dates": {}}
for f in ("lender", "broker", "lo"):
    out["names"][f] = collections.Counter(r.get(f) for r in rows if r.get(f)).most_common()
lc = collections.defaultdict(collections.Counter)
for r in rows:
    if r.get("lo"):
        lc[r["lo"]][r.get("broker") or ("lender: " + (r.get("lender") or "?"))] += 1
out["lo_companies"] = {k: v.most_common() for k, v in lc.items()}
for r in rows:
    a = r.get("county") or "Brooklyn"
    d = out["dates"].setdefault(a, {"recorded": collections.Counter(), "closing": collections.Counter()})
    d["recorded"][(r.get("recorded_date") or "none")[:7]] += 1
    d["closing"][(r.get("closing_date") or "none")[:4]] += 1
try:
    out["feedback"] = json.loads((ROOT / "feedback.json").read_text())
except (FileNotFoundError, json.JSONDecodeError):
    out["feedback"] = []
json.dump(out, sys.stdout, indent=1, default=dict)
