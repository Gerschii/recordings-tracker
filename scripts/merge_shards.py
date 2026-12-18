"""Combine the results of the parallel scanning jobs (one folder per job) into data/.

    python scripts/merge_shards.py shards/

Each job uploads its data/extractions/*.json, signers.json, docfacts.json, drive_processed.json
and run_log.json. Extraction files are one per document, so they are copied as-is; the JSON maps
are merged key by key; new run-log entries from each job are appended.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
MAPS = ["signers.json", "docfacts.json", "drive_processed.json"]


def load(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def main(folder: str) -> int:
    shards = sorted(p for p in Path(folder).iterdir() if p.is_dir())
    maps = {m: load(DATA / m, {}) for m in MAPS}
    log = load(DATA / "run_log.json", [])
    seen = {json.dumps(e, sort_keys=True) for e in log}
    copied = 0
    for s in shards:
        for sub in ("extractions", "county_extractions"):
            for f in (s / sub).glob("*.json") if (s / sub).is_dir() else []:
                dest = DATA / sub / f.name
                if not dest.exists() or dest.read_bytes() != f.read_bytes():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(f, dest)
                    copied += 1
        for m in MAPS:
            maps[m].update(load(s / m, {}))
        for e in load(s / "run_log.json", []):
            k = json.dumps(e, sort_keys=True)
            if k not in seen:
                seen.add(k)
                log.append(e)
    for m, v in maps.items():
        (DATA / m).write_text(json.dumps(v, indent=1, sort_keys=True) + "\n")
    (DATA / "run_log.json").write_text(json.dumps(log[-200:], indent=1))
    print(f"merged {len(shards)} job results: {copied} extraction files updated")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "shards"))
