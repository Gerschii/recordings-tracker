"""Page-image sources for phase-2 extraction.

ACRIS's bandwidth policy denies access to automated scripts that capture data from the
website (https://a836-acris.nyc.gov/BandwidthPolicy/ACRIS-BW-POL.html) and points bulk
users to the City Register's subscription data services. So nothing here downloads from
the ACRIS web viewer. Images come from:

  local         (default) data/images/<document_id>/, filled by hand or by a licensed feed.
                Accepts page files (png/jpg/gif/webp/tif/bmp, ordered by the last number in the
                file name), or a single multi-page PDF or TIFF.
  subscription  City Register subscription feed: implement SubscriptionSource.fetch() once you
                have access. It must write into data/images/<document_id>/, so every image is
                downloaded once (that folder is kept in the GitHub Actions cache, not in git).

Pick one with IMAGE_SOURCE=local|subscription.
"""
from __future__ import annotations

import io
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGES_DIR = ROOT / "data" / "images"
PAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".bmp"}


def page_order(total: int) -> list[int]:
    """OCR order: pages 1-3, then the last 3 pages (signature / NMLS block), then the rest.

    ACRIS PDFs start with the City Register cover page, so the instrument's own first page
    (the lender definition, often the NMLS block) is page 2.
    """
    first = [1, 2, 3, total, total - 1, total - 2]
    seen, out = set(), []
    for p in first + list(range(2, total + 1)):
        if 1 <= p <= total and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _num(path: Path) -> tuple:
    m = re.findall(r"\d+", path.stem)
    return (int(m[-1]) if m else 0, path.name)


def in_shard(document_id: str) -> bool:
    """OCR_SHARD="3/16": this job only reads documents whose number falls in share 3 of 16, so 16
    GitHub jobs can scan side by side without doing the same document twice."""
    spec = os.environ.get("OCR_SHARD", "").strip()
    if not spec:
        return True
    i, n = (int(x) for x in spec.split("/"))
    digits = re.sub(r"\D", "", document_id) or "0"
    return int(digits) % n == i


class LocalDropSource:
    name = "local"

    def __init__(self, root: Path = IMAGES_DIR):
        self.root = root

    def folder(self, document_id: str) -> Path:
        return self.root / document_id

    def _files(self, document_id: str) -> list[Path]:
        d = self.folder(document_id)
        if not d.is_dir():
            return []
        return sorted((p for p in d.iterdir() if p.is_file() and p.suffix.lower() in PAGE_TYPES | {".pdf"}), key=_num)

    def available(self, document_id: str) -> bool:
        return in_shard(document_id) and bool(self._files(document_id))

    def _container(self, document_id: str) -> Path | None:
        files = self._files(document_id)
        if len(files) == 1 and files[0].suffix.lower() in (".pdf", ".tif", ".tiff"):
            return files[0]
        return None

    def count(self, document_id: str) -> int:
        c = self._container(document_id)
        if c is None:
            return len(self._files(document_id))
        if c.suffix.lower() == ".pdf":
            from pypdf import PdfReader
            return len(PdfReader(str(c)).pages)
        from PIL import Image
        with Image.open(c) as im:
            return getattr(im, "n_frames", 1)

    def load(self, document_id: str, page: int):
        """Page `page` (1-based) as a PIL image."""
        from PIL import Image
        c = self._container(document_id)
        if c is None:
            with Image.open(self._files(document_id)[page - 1]) as im:
                im.load()
                return im.copy()
        if c.suffix.lower() == ".pdf":  # scanned PDFs: one embedded image per page
            from pypdf import PdfReader
            imgs = PdfReader(str(c)).pages[page - 1].images
            if not imgs:
                raise ValueError(f"{document_id} page {page}: PDF page has no embedded image")
            biggest = max(imgs, key=lambda i: len(i.data))
            return Image.open(io.BytesIO(biggest.data)).copy()
        with Image.open(c) as im:
            im.seek(page - 1)
            return im.copy()


class SubscriptionSource(LocalDropSource):
    """City Register subscription feed. Fill in fetch() when access is granted.

    Contract: fetch(document_id) downloads the document's pages into
    data/images/<document_id>/ (one request at a time, 1-2 s apart, backoff on errors,
    stop and raise if refused) and returns True if pages were saved. Cached documents are
    never re-downloaded.
    """
    name = "subscription"

    def fetch(self, document_id: str) -> bool:
        raise NotImplementedError("City Register subscription feed not configured")

    def available(self, document_id: str) -> bool:
        return super().available(document_id) or self.fetch(document_id)


def get_source():
    kind = os.environ.get("IMAGE_SOURCE", "local")
    return {"local": LocalDropSource, "subscription": SubscriptionSource}[kind]()


def encode_png(img, width: int = 1500) -> bytes:
    """Grayscale PNG, downscaled to `width` px wide (never upscaled)."""
    from PIL import Image
    img = img.convert("L")
    if img.width > width:
        img = img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
