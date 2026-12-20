"""Shrink the JSON the site downloads: keep only the loan fields the page actually uses
(found by scanning site/index.html for t.<field> and the CSV column list)."""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
page = (ROOT / "site/index.html").read_text()
used = set(re.findall(r"\bt\.(\w+)", page)) | set(re.findall(r'"(\w+)"', page))
for f in sys.argv[1:]:
    p = Path(f)
    d = json.loads(p.read_text())
    before = p.stat().st_size
    d["transactions"] = [{k: v for k, v in t.items() if k in used} for t in d.get("transactions", [])]
    p.write_text(json.dumps(d, separators=(",", ":")))
    print(f"{p.name}: {before // 1024} KB -> {p.stat().st_size // 1024} KB")
