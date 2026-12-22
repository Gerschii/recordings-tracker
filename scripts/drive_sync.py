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
import urllib.parse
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
# Counties with no open data feed: a person drops the mortgage PDFs (any file name, or zips of
# them) into a subfolder of the Drive folder; each becomes data/images/<prefix>-<name>/.
COUNTIES = {"si": "Staten Island", "oc": "Ocean County", "rc": "Rockland County", "or": "Orange County NY", "sc": "Sullivan County"}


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


# ---------------------------------------------------------------- private folder (service account)
# With GDRIVE_SA_KEY (the robot account's JSON key, a GitHub secret) the folder can stay private:
# it is shared with the robot as Editor. The robot can then also post the list of PDFs still
# needed and move finished zips into an "Archive" subfolder.

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
LIST_NAME = "PDFs still needed.csv"
ARCHIVE_NAME = "Archive"
FOLDER_MIME = "application/vnd.google-apps.folder"


class Drive:
    def __init__(self, key_json: str):
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request
        import requests
        creds = service_account.Credentials.from_service_account_info(
            json.loads(key_json), scopes=["https://www.googleapis.com/auth/drive"])
        creds.refresh(Request())
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {creds.token}"
        self.common = {"supportsAllDrives": "true"}

    def _req(self, method: str, url: str, **kw):
        for i in range(4):
            r = self.s.request(method, url, timeout=300, **kw)
            if r.status_code < 500 and r.status_code != 429:
                r.raise_for_status()
                return r
            time.sleep(2 ** (i + 1))
        r.raise_for_status()
        return r

    def children(self, folder_id: str) -> list[dict]:
        out, token = [], None
        while True:
            params = {"q": f"'{folder_id}' in parents and trashed=false", "pageSize": 1000,
                      "fields": "nextPageToken,files(id,name,mimeType)", "includeItemsFromAllDrives": "true",
                      **self.common}
            if token:
                params["pageToken"] = token
            j = self._req("GET", f"{API}/files", params=params).json()
            out += j.get("files", [])
            token = j.get("nextPageToken")
            if not token:
                return out

    def download(self, file_id: str) -> bytes:
        return self._req("GET", f"{API}/files/{file_id}", params={"alt": "media", **self.common}).content

    def archive_folder(self, folder_id: str, name: str = ARCHIVE_NAME) -> str | None:
        for f in self.children(folder_id):
            if f["mimeType"] == FOLDER_MIME and f["name"] == name:
                return f["id"]
        try:
            j = self._req("POST", f"{API}/files", params=self.common,
                          json={"name": name, "mimeType": FOLDER_MIME, "parents": [folder_id]}).json()
            log(f"created the '{name}' folder")
            return j["id"]
        except Exception as e:  # noqa: BLE001
            log(f"could not create the '{name}' folder ({e}); create it by hand in the Drive folder")
            return None

    def move(self, file_id: str, src: str, dest: str) -> None:
        self._req("PATCH", f"{API}/files/{file_id}", params={"addParents": dest, "removeParents": src, **self.common})

    def put_tabs(self, sheet_id: str, path: Path) -> None:
        """First tab: the PDFs-still-needed list, replaced each run. Second tab "Zillow estimates":
        one row per property; new properties are appended and nothing typed in is ever changed."""
        meta = self._req("GET", f"{SHEETS}/{sheet_id}", params={"fields": "sheets.properties"}).json()
        tabs = [x["properties"] for x in meta["sheets"]]
        first = next(t for t in tabs if t["title"] != ZILLOW_TAB)["title"]
        rows = list(csv.reader(io.StringIO(sheet_safe_csv(path).decode())))
        rows = [[re.sub(r'^="(\d+)"$', r"\1", v) for v in r] for r in rows]   # RAW keeps IDs as text
        self._req("POST", f"{SHEETS}/{sheet_id}/values/{urllib.parse.quote(_tab(first))}:clear", json={})
        self._req("PUT", f"{SHEETS}/{sheet_id}/values/{urllib.parse.quote(_tab(first) + '!A1')}",
                  params={"valueInputOption": "RAW"}, json={"values": rows})
        log(f"updated tab '{first}' ({len(rows) - 1} rows)")
        if not any(t["title"] == ZILLOW_TAB for t in tabs):
            self._req("POST", f"{SHEETS}/{sheet_id}:batchUpdate",
                      json={"requests": [{"addSheet": {"properties": {"title": ZILLOW_TAB}}}]})
            self._req("PUT", f"{SHEETS}/{sheet_id}/values/{urllib.parse.quote(_tab(ZILLOW_TAB) + '!A1')}",
                      params={"valueInputOption": "RAW"}, json={"values": [ZILLOW_HEAD]})
            log(f"added tab '{ZILLOW_TAB}'")
        have = self._req("GET", f"{SHEETS}/{sheet_id}/values/{urllib.parse.quote(_tab(ZILLOW_TAB) + '!A:D')}").json()
        pk = lambda r: "|".join((list(r) + ["", "", "", ""])[1:4]).upper()   # area|address|unit  # noqa: E731
        known = {pk(r) for r in have.get("values", []) if r}
        new = [r for r in all_properties() if pk(r) not in known]
        if new:
            self._req("POST", f"{SHEETS}/{sheet_id}/values/{urllib.parse.quote(_tab(ZILLOW_TAB) + '!A1')}:append",
                      params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}, json={"values": new})
        log(f"'{ZILLOW_TAB}': {len(new)} new properties added")
        self.post_messages(sheet_id, [t["title"] for t in tabs])

    def post_messages(self, sheet_id: str, titles: list[str]) -> None:
        """'Messages' tab: a shared message board. Messages from Claude live in messages_from_claude.json
        (id, text); each is appended once. Assistants reply in new rows with their name."""
        try:
            outbox = json.loads((ROOT / "messages_from_claude.json").read_text())
        except FileNotFoundError:
            return
        tab = _tab("Messages")
        if "Messages" not in titles:
            self._req("POST", f"{SHEETS}/{sheet_id}:batchUpdate", json={"requests": [{"addSheet": {"properties": {"title": "Messages"}}}]})
            self._req("PUT", f"{SHEETS}/{sheet_id}/values/{urllib.parse.quote(tab + '!A1')}", params={"valueInputOption": "RAW"},
                      json={"values": [["id", "date (UTC)", "from", "message"],
                                       ["", "", "", "Reply by adding a new row below: today's date, your name in 'from', and your message."]]})
        have = self._req("GET", f"{SHEETS}/{sheet_id}/values/{urllib.parse.quote(tab + '!A:A')}").json()
        posted = {r[0] for r in have.get("values", []) if r}
        new = [[m["id"], m["date"], "Claude (for Gershy)", m["text"]] for m in outbox if m["id"] not in posted]
        if new:
            self._req("POST", f"{SHEETS}/{sheet_id}/values/{urllib.parse.quote(tab + '!A1')}:append",
                      params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}, json={"values": new})
        log(f"'Messages': {len(new)} new message(s) posted")

    def put_list(self, folder_id: str, path: Path) -> None:
        """Replace the contents of the list file in the folder (the robot can't own new files in
        a personal Drive, so the file must exist; it's created on the first run if Drive allows it)."""
        existing = [f for f in self.children(folder_id) if f["name"] in (LIST_NAME, LIST_NAME[:-4])]
        body = sheet_safe_csv(path)
        if existing and existing[0]["mimeType"] == SHEET_MIME:
            try:
                self.put_tabs(existing[0]["id"], path)
                return
            except Exception as e:  # noqa: BLE001 - fall back to replacing the whole file
                log(f"Sheets API update failed ({str(e)[:200]}); replacing the file instead, "
                    "which drops extra tabs. Enable the Google Sheets API for the robot's project to fix.")
        if existing:
            self._req("PATCH", f"{UPLOAD}/files/{existing[0]['id']}", params={"uploadType": "media", **self.common},
                      data=body, headers={"Content-Type": "text/csv"})
            log(f"updated '{LIST_NAME}' in the Drive folder")
            return
        meta = json.dumps({"name": LIST_NAME, "parents": [folder_id]})
        boundary = "trackerboundary"
        payload = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
                   f"--{boundary}\r\nContent-Type: text/csv\r\n\r\n").encode() + body + f"\r\n--{boundary}--".encode()
        try:
            self._req("POST", f"{UPLOAD}/files", params={"uploadType": "multipart", **self.common}, data=payload,
                      headers={"Content-Type": f"multipart/related; boundary={boundary}"})
            log(f"created '{LIST_NAME}' in the Drive folder")
        except Exception as e:  # noqa: BLE001
            log(f"could not create '{LIST_NAME}' ({e}). Put any file with that exact name in the folder once; "
                "it will be overwritten with the list every day.")


SHEET_MIME = "application/vnd.google-apps.spreadsheet"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
ZILLOW_TAB = "Zillow estimates"
ZILLOW_HEAD = ["document_id", "area", "address", "unit", "google_maps", "Zestimate", "date checked"]


def _tab(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def all_properties() -> list[list[str]]:
    """One row per property across every area: the newest loan's document_id, area, address."""
    rows = []
    for f in (ROOT / "data/transactions.json", ROOT / "data/county.json"):
        try:
            rows += json.loads(f.read_text())["transactions"]
        except (FileNotFoundError, KeyError, json.JSONDecodeError):
            pass
    seen: dict[str, dict] = {}
    for t in rows:
        if not t.get("address"):
            continue
        key = (str(t["bbl"]) + "|" + (t.get("unit") or "") if t.get("bbl") else "") or (t.get("county", "") + "|" + re.sub(r"[^A-Z0-9]", "", t["address"].upper())
                                          + "|" + (t.get("unit") or ""))
        when = t.get("recorded_date") or ""
        if key not in seen or when > (seen[key].get("recorded_date") or ""):
            seen[key] = t
    out = []
    for t in sorted(seen.values(), key=lambda t: t.get("recorded_date") or "", reverse=True):
        area = t.get("county") or "Brooklyn"
        where = " ".join(x for x in [t["address"], "#" + t["unit"] if t.get("unit") else "",
                                     {"Brooklyn": "Brooklyn, NY", "Staten Island": "Staten Island, NY"}.get(area, area)] if x)
        out.append([t["document_id"], area, t["address"], t.get("unit") or "",
                    "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(where)])
    return out


def sheet_safe_csv(path: Path) -> bytes:
    """The list file is opened as a Google Sheet, which turns long numbers such as document IDs
    into 2.03E+15. Write every value of 12+ digits as ="..." so the sheet keeps it as text."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    note = ROOT / "assistant_note.txt"   # optional message shown as the first row under the header
    with path.open(newline="") as f:
        for i, row in enumerate(csv.reader(f)):
            w.writerow([f'="{v}"' if re.fullmatch(r"\d{12,}", v) else v for v in row])
            if i == 0 and note.exists() and note.read_text().strip():
                w.writerow(["NOTE", note.read_text().strip()] + [""] * max(0, len(row) - 2))
    return out.getvalue().encode()


def drive_from_env() -> "Drive | None":
    key = os.environ.get("GDRIVE_SA_KEY", "").strip()
    return Drive(key) if key else None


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


def county_id(prefix: str, filename: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9]+", "-", Path(filename).stem).strip("-")[:60]
    return f"{prefix}-{stem}"


def save_county_pdf(prefix: str, filename: str, body: bytes) -> int:
    if not body.startswith(b"%PDF"):
        return 0
    doc_id = county_id(prefix, filename)
    if not in_shard(doc_id):
        return 0
    dest = IMAGES / doc_id / f"{doc_id}.pdf"
    if dest.exists():
        return 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    return 1


def sync_counties(drive: "Drive", folder_id: str, processed: dict) -> int:
    total = 0
    for prefix, name in COUNTIES.items():
        sub = drive.archive_folder(folder_id, name)
        if not sub:
            continue
        for f in drive.children(sub):
            low = f["name"].lower()
            if f["mimeType"] == FOLDER_MIME or f["id"] in processed or not low.endswith((".zip", ".pdf")):
                continue
            try:
                data = drive.download(f["id"])
            except Exception as e:  # noqa: BLE001
                log(f"  {name}/{f['name']}: download failed ({e}); will retry next run")
                continue
            new = 0
            if low.endswith(".pdf"):
                new = save_county_pdf(prefix, f["name"], data)
            elif data.startswith(b"PK") and len(data) <= MAX_ZIP_BYTES:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    for info in z.infolist():
                        if not info.is_dir() and info.filename.lower().endswith(".pdf") and info.file_size <= MAX_ZIP_BYTES:
                            new += save_county_pdf(prefix, info.filename, z.read(info))
            processed[f["id"]] = {"name": f"{name}/{f['name']}", "pdfs_new": new, "county": prefix,
                                  "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            total += new
            time.sleep(1)
        log(f"{name}: {total} new PDFs so far")
    return total


def brooklyn_files(drive: "Drive", folder_id: str, depth: int = 3) -> list[dict]:
    """Brooklyn zips: files in the main folder and in any subfolder an assistant made there
    (except the county folders and Archive), with "parent" set to the folder each sits in."""
    out = []
    for f in drive.children(folder_id):
        if f["mimeType"] == FOLDER_MIME:
            if depth and f["name"] not in COUNTIES.values() and f["name"] != ARCHIVE_NAME:
                sub = brooklyn_files(drive, f["id"], depth - 1)
                if sub:
                    log(f"subfolder '{f['name']}': {len(sub)} files")
                out += sub
        else:
            out.append({**f, "parent": folder_id})
    return out


def sync(folder_id: str) -> None:
    processed = load_processed()
    drive = drive_from_env()
    try:
        if drive:
            files = [(f["id"], f["name"]) for f in brooklyn_files(drive, folder_id)]
        else:
            files = list_folder(folder_id)
    except Exception as e:  # noqa: BLE001
        log(f"Drive folder not readable ({e}): share it with the robot account, or by link. Skipping.")
        return
    zips = [(i, n) for i, n in files if n.lower().endswith(".zip") and i not in processed]
    log(f"Drive folder: {len(files)} files, {len(zips)} new zips")
    total = 0
    for file_id, name in zips:
        try:
            data = drive.download(file_id) if drive else get(FILE_URL.format(file_id))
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
    if drive:
        try:
            total += sync_counties(drive, folder_id, processed)
        except Exception as e:  # noqa: BLE001
            log(f"county folders skipped ({e})")
    PROCESSED.write_text(json.dumps(processed, indent=1, sort_keys=True) + "\n")
    log(f"unpacked {total} new PDFs")


NEEDED_COLS = ["document_id", "doc_type", "amount", "recorded_date", "address", "unit", "purpose",
               "acris_lender", "mers", "acris_viewer_url"]
VIEWER = "https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentImageView?doc_id={}"


def prune() -> None:
    """Rebuild the Brooklyn PDFs-still-needed list from every stored loan: each mortgage or CEMA
    agreement whose PDF has not been dropped in or read yet, newest recording first."""
    path = REVIEW_LISTS[0]
    before = 0
    if path.exists():
        with path.open(newline="") as f:
            before = sum(1 for _ in csv.DictReader(f))
    try:
        txns = json.loads((ROOT / "data/transactions.json").read_text())["transactions"]
    except FileNotFoundError:
        return
    rows = []
    for t in txns:
        for d in t.get("documents") or []:
            doc = d["document_id"]
            if d.get("doc_type") not in ("MTGE", "AGMT") or not d.get("amount"):
                continue
            if (IMAGES / doc / f"{doc}.pdf").exists() or (ROOT / "data" / "extractions" / f"{doc}.json").exists():
                continue
            rows.append({"document_id": doc, "doc_type": d["doc_type"], "amount": d["amount"],
                         "recorded_date": d.get("recorded_date") or t.get("recorded_date"), "address": t.get("address"),
                         "unit": t.get("unit") or "", "purpose": t.get("purpose"), "acris_lender": t.get("lender_raw") or "",
                         "mers": t.get("mers"), "acris_viewer_url": VIEWER.format(doc)})
    rows.sort(key=lambda r: (r["recorded_date"] or "", r["document_id"]), reverse=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=NEEDED_COLS)
        w.writeheader()
        w.writerows(rows)
    log(f"{path.relative_to(ROOT)}: {before} -> {len(rows)} still needed")


def finish(folder_id: str) -> None:
    """After every job has its PDFs: move processed zips into Archive, post the list of PDFs still needed."""
    drive = drive_from_env()
    if not drive:
        log("GDRIVE_SA_KEY not set: leaving zips in place, list not posted")
        return
    processed = load_processed()
    files = brooklyn_files(drive, folder_id)
    done = [f for f in files if f["name"].lower().endswith(".zip") and f["id"] in processed]
    if done:
        dest = drive.archive_folder(folder_id)
        if dest:
            for f in done:
                drive.move(f["id"], f["parent"], dest)
            log(f"moved {len(done)} processed zips to '{ARCHIVE_NAME}'")
    for name in COUNTIES.values():
        sub = drive.archive_folder(folder_id, name)
        if not sub:
            continue
        done = [f for f in drive.children(sub) if f["id"] in processed and f["mimeType"] != FOLDER_MIME]
        if done:
            dest = drive.archive_folder(sub)
            if dest:
                for f in done:
                    drive.move(f["id"], sub, dest)
                log(f"moved {len(done)} processed files to '{name}/{ARCHIVE_NAME}'")
    if REVIEW_LISTS[0].exists():
        drive.put_list(folder_id, REVIEW_LISTS[0])


def feedback(folder_id: str, tab_name: str = "Feedback") -> list[list[str]]:
    """Rows of a tab of the list sheet (Feedback: from the site's button; Messages: the message board)."""
    drive = drive_from_env()
    sheet = next((f for f in drive.children(folder_id) if f["name"] in (LIST_NAME, LIST_NAME[:-4])
                  and f["mimeType"] == SHEET_MIME), None)
    if not sheet:
        return []
    try:
        j = drive._req("GET", f"{SHEETS}/{sheet['id']}/values/{urllib.parse.quote(_tab(tab_name))}").json()
    except Exception:  # noqa: BLE001 - no Feedback tab yet
        return []
    return j.get("values", [])


def check() -> int:
    folder = os.environ.get("DRIVE_FOLDER_ID", "").strip()
    drive = drive_from_env()
    log(f"DRIVE_FOLDER_ID set: {bool(folder)}; robot key set: {bool(drive)}")
    if not (folder and drive):
        return 1
    try:
        files = drive.children(folder)
    except Exception as e:  # noqa: BLE001
        log(f"Robot can NOT open the folder: {e}")
        return 1
    zips = sum(1 for f in files if f["name"].lower().endswith(".zip"))
    log(f"Robot opened the folder: {len(files)} items, {zips} zips")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prune", action="store_true", help="remove rows whose PDF is now on hand from the review lists")
    ap.add_argument("--finish", action="store_true", help="archive processed zips and post the PDFs-still-needed list (robot account)")
    ap.add_argument("--count-new", action="store_true", help="print how many zips have not been read yet")
    ap.add_argument("--check", action="store_true", help="confirm the robot account can open the folder")
    ap.add_argument("--feedback", action="store_true", help="print the Feedback tab as JSON")
    args = ap.parse_args(argv)
    if args.feedback:
        print(json.dumps({"feedback": feedback(os.environ["DRIVE_FOLDER_ID"]),
                          "messages": feedback(os.environ["DRIVE_FOLDER_ID"], "Messages")}))
        return 0
    if args.check:
        return check()
    if args.count_new:
        folder, drive = os.environ.get("DRIVE_FOLDER_ID", "").strip(), drive_from_env()
        processed = load_processed()
        try:
            files = ([(f["id"], f["name"]) for f in brooklyn_files(drive, folder)]
                     if drive else list_folder(folder)) if folder else []
        except Exception as e:  # noqa: BLE001
            log(f"Drive folder not readable ({e})"); files = []
        n = sum(1 for i, nm in files if nm.lower().endswith(".zip") and i not in processed)
        if drive and folder:
            try:
                for f in drive.children(folder):
                    if f["mimeType"] == FOLDER_MIME and f["name"] in COUNTIES.values():
                        n += sum(1 for g in drive.children(f["id"]) if g["mimeType"] != FOLDER_MIME
                                 and g["name"].lower().endswith((".zip", ".pdf")) and g["id"] not in processed)
            except Exception as e:  # noqa: BLE001
                log(f"county folders not readable ({e})")
        print(n)
        return 0
    if args.prune:
        prune()
        return 0
    folder = os.environ.get("DRIVE_FOLDER_ID", "").strip()
    if not folder:
        log("DRIVE_FOLDER_ID not set; nothing to sync")
        return 0
    if args.finish:
        finish(folder)
    else:
        sync(folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
