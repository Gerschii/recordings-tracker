"""Pick up mortgage PDFs that were dropped as zips into a shared Google Drive folder.

Runs in GitHub Actions before scripts/extract.py, so no person or Claude session has to
download anything. The folder ID comes from the DRIVE_FOLDER_ID secret (never committed:
anyone with the ID could open the folder while it is shared by link).

    DRIVE_FOLDER_ID=... python scripts/drive_sync.py          # download new zips, unpack PDFs
    python scripts/drive_sync.py --prune                       # drop rows with PDFs from the review lists

Each zip is downloaded once: its Drive file ID is recorded in data/drive_processed.json.
Only files named <16-digit document_id>.pdf are unpacked, into data/images/<id>/<id>.pdf
(git-ignored; kept between runs by the Actions cache).
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import os
import re
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from images import in_shard  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / "data" / "images"
PROCESSED = ROOT / "data" / "drive_processed.json"
REVIEW_LISTS = [ROOT / "data" / "review" / "pdfs_still_needed.csv"]
LIST_URL = "https://drive.google.com/embeddedfolderview?id={}"
FILE_URL = "https://drive.usercontent.google.com/download?id={}&export=download&confirm=t"
PDF_NAME = re.compile(r"(?:^|/)(\d{16})\.pdf$", re.I)
MAX_ZIP_BYTES = 300 * 1024 * 1024


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def get(url: str, tries: int = 4) -> bytes:
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "recordings-tracker"})
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.read(MAX_ZIP_BYTES + 1)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404):
                raise
            if i == tries - 1:
                raise
        except OSError:
            if i == tries - 1:
                raise
        time.sleep(2 ** (i + 1))
    raise RuntimeError("unreachable")


def list_folder(folder_id: str) -> list[tuple[str, str]]:
    """(file_id, name) for each file in a link-shared folder."""
    page = get(LIST_URL.format(folder_id)).decode("utf-8", "replace")
    out = []
    for href, name in re.findall(r'<a href="([^"]+)"[^>]*>.*?flip-entry-title">([^<]+)<', page, flags=re.S):
        m = re.search(r"/file/d/([\w-]+)", html.unescape(href))
        if m:
            out.append((m.group(1), html.unescape(name).strip()))
    return out


def load_processed() -> dict:
    try:
        return json.loads(PROCESSED.read_text())
    except FileNotFoundError:
        return {}


def unpack(data: bytes) -> tuple[int, int]:
    """Write the PDFs in a zip into data/images. Returns (new, already present)."""
    new = old = 0
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            m = PDF_NAME.search(info.filename)
            if info.is_dir() or not m or info.file_size > MAX_ZIP_BYTES:
                continue
            doc_id = m.group(1)
            if not in_shard(doc_id):
                continue  # another parallel job reads this one
            dest = IMAGES / doc_id / f"{doc_id}.pdf"
            if dest.exists():
                old += 1
                continue
            body = z.read(info)
            if not body.startswith(b"%PDF"):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
            new += 1
    return new, old


def sync(folder_id: str) -> None:
    processed = load_processed()
    try:
        files = list_folder(folder_id)
    except urllib.error.HTTPError as e:
        log(f"Drive folder not readable (HTTP {e.code}): is it shared as 'Anyone with the link'? Skipping.")
        return
    zips = [(i, n) for i, n in files if n.lower().endswith(".zip") and i not in processed]
    log(f"Drive folder: {len(files)} files, {len(zips)} new zips")
    total = 0
    for file_id, name in zips:
        try:
            data = get(FILE_URL.format(file_id))
        except Exception as e:  # noqa: BLE001 - one bad file should not stop the rest
            log(f"  {name}: download failed ({e}); will retry next run")
            continue
        if len(data) > MAX_ZIP_BYTES or not data.startswith(b"PK"):
            log(f"  {name}: not a zip or too large; will retry next run")
            continue
        try:
            new, old = unpack(data)
        except zipfile.BadZipFile:
            log(f"  {name}: damaged zip; will retry next run")
            continue
        total += new
        processed[file_id] = {"name": name, "pdfs_new": new, "pdfs_already_had": old,
                              "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        log(f"  {name}: {new} new PDFs, {old} already had")
        time.sleep(1)
    PROCESSED.write_text(json.dumps(processed, indent=1, sort_keys=True) + "\n")
    log(f"unpacked {total} new PDFs")


def prune() -> None:
    for path in REVIEW_LISTS:
        if not path.exists():
            continue
        with path.open(newline="") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            continue
        keep = [r for r in rows if not (IMAGES / r["document_id"] / f"{r['document_id']}.pdf").exists()
                and not (ROOT / "data" / "extractions" / f"{r['document_id']}.json").exists()]
        with path.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(keep)
        log(f"{path.relative_to(ROOT)}: {len(rows)} -> {len(keep)} still needed")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prune", action="store_true", help="remove rows whose PDF is now on hand from the review lists")
    args = ap.parse_args(argv)
    if args.prune:
        prune()
        return 0
    folder = os.environ.get("DRIVE_FOLDER_ID", "").strip()
    if not folder:
        log("DRIVE_FOLDER_ID not set; nothing to sync")
        return 0
    sync(folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
