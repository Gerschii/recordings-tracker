"""Tesseract OCR with preprocessing (grayscale, 300 dpi, deskew) and a per-page cache.

The cache lives next to the images, in data/images/<document_id>/ocr/page-<n>.tsv, so it travels
with them in the GitHub Actions cache and a page is never OCR'd twice.
"""
from __future__ import annotations

import csv
import io
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

TARGET_DPI = 300
LETTER_WIDTH_IN = 8.5


@dataclass
class Line:
    text: str
    top: int
    bottom: int
    conf: float


@dataclass
class PageText:
    page: int
    width: int
    height: int
    lines: list[Line] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(ln.text for ln in self.lines)

    @property
    def mean_conf(self) -> float:
        confs = [ln.conf for ln in self.lines if ln.conf >= 0]
        return round(sum(confs) / len(confs), 1) if confs else 0.0


def preprocess(img):
    """Grayscale, rescale to ~300 dpi, deskew. Returns a PIL 'L' image."""
    from PIL import Image
    img = img.convert("L")
    dpi = float(img.info.get("dpi", (0, 0))[0] or 0)
    if not 50 <= dpi <= 1200:  # missing or bogus (ACRIS PDFs say 1 dpi): infer from a letter-size page width
        dpi = img.width / LETTER_WIDTH_IN
    if abs(dpi - TARGET_DPI) > 15:
        scale = TARGET_DPI / dpi
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    angle = skew_angle(img)
    if abs(angle) >= 0.2:
        img = img.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=255)
    return img


def skew_angle(img, limit: float = 5.0, step: float = 0.25) -> float:
    """Small-angle skew by projection profile: the rotation whose row sums vary most."""
    import numpy as np
    from PIL import Image
    small = img.copy()
    small.thumbnail((1000, 1000))
    ink = (np.asarray(small) < 128)
    if ink.mean() < 0.002:
        return 0.0
    base = Image.fromarray((ink * 255).astype("uint8"))
    best, best_score = 0.0, -1.0
    a = -limit
    while a <= limit + 1e-9:
        rows = np.asarray(base.rotate(a, resample=Image.NEAREST, fillcolor=0)).sum(axis=1).astype(float)
        score = float(np.var(np.diff(rows)))
        if score > best_score:
            best, best_score = a, score
        a += step
    return round(best, 2)


def run_tesseract(img) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    out = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "3", "-l", "eng", "tsv"],
                         input=buf.getvalue(), capture_output=True, check=True, timeout=180)
    return out.stdout.decode("utf-8", "replace")


def parse_tsv(tsv: str, page: int) -> PageText:
    rows = list(csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE))
    pt = PageText(page, 0, 0)
    lines: dict[tuple, list] = {}
    for r in rows:
        try:
            level = int(r["level"])
        except (KeyError, TypeError, ValueError):
            continue
        if level == 1:
            pt.width, pt.height = int(r["width"]), int(r["height"])
        if level == 5 and (r.get("text") or "").strip():
            key = (r["block_num"], r["par_num"], r["line_num"])
            lines.setdefault(key, []).append(r)
    for words in lines.values():
        top = min(int(w["top"]) for w in words)
        bottom = max(int(w["top"]) + int(w["height"]) for w in words)
        confs = [float(w["conf"]) for w in words if float(w["conf"]) >= 0]
        pt.lines.append(Line(" ".join(w["text"] for w in words), top, bottom,
                             sum(confs) / len(confs) if confs else -1))
    pt.lines.sort(key=lambda ln: ln.top)
    return pt


def ocr_page(source, document_id: str, page: int, cache_dir: Path | None = None) -> tuple[PageText, bool]:
    """(page text, from_cache). Never OCRs a cached page twice."""
    cache_dir = cache_dir or source.folder(document_id) / "ocr"
    f = cache_dir / f"page-{page}.tsv"
    if f.exists():
        return parse_tsv(f.read_text(), page), True
    tsv = run_tesseract(preprocess(source.load(document_id, page)))
    cache_dir.mkdir(parents=True, exist_ok=True)
    f.write_text(tsv)
    return parse_tsv(tsv, page), False


# ---------------------------------------------------------------- packed originator footers
# Form 3033 (2021) prints "Loan Originator: ... NMLSR ID ..." / "Loan Originator Organization: ..."
# in small type with almost no line spacing, often at the foot of the signature page. Tesseract
# merges such lines into one unreadable line. Re-reading that strip line by line fixes it.

import re as _re

ORIGINATOR_GARBLED = _re.compile(r"(?i)(?:[gq]|[il1])[il1]?n[ae][lt][oe]r|[gc]r?aan[il1]?[sz]|rgina|rigin[ae]t")


def needs_reread(pt: PageText) -> list[Line]:
    """Lines that look like a packed originator block (garbled anchors)."""
    return [ln for ln in pt.lines if ORIGINATOR_GARBLED.search(ln.text)]


def _strips(img, line_h: float) -> list[tuple[int, int]]:
    import numpy as np
    rows = (np.asarray(img) < 128).sum(1).astype(float)
    r = np.convolve(rows, np.ones(3) / 3, mode="same")
    ink = np.where(r > r.max() * 0.05)[0] if r.max() else []
    if not len(ink):
        return []
    top, bot = int(ink[0]), int(ink[-1])
    n = max(1, round((bot - top) / line_h))
    cuts = [top]
    for i in range(1, n):
        c, w = top + i * (bot - top) / n, max(2, int(line_h * 0.35))
        lo, hi = int(c - w), int(c + w)
        cuts.append(lo + int(np.argmin(r[lo:hi])))
    cuts.append(bot + 2)
    return [(max(0, cuts[i] - 2), cuts[i + 1] + 2) for i in range(n)]


def reread_block(source, document_id: str, page: int, pt: PageText, cache_dir: Path | None = None) -> list[str]:
    """Re-OCR the packed originator block on a page one line at a time (2x scale, psm 7). Cached."""
    cache_dir = cache_dir or source.folder(document_id) / "ocr"
    f = cache_dir / f"page-{page}.reread.txt"
    if f.exists():
        return f.read_text().splitlines()
    anchors = needs_reread(pt)
    if not anchors:
        return []
    from PIL import Image
    img = preprocess(source.load(document_id, page))
    sy = img.height / pt.height if pt.height else 1.0
    line_h = min(ln.bottom - ln.top for ln in anchors) * sy or 36
    top = int(min(ln.top for ln in anchors) * sy - 1.5 * line_h)
    bot = int(max(ln.bottom for ln in anchors) * sy + 0.8 * line_h)
    crop = img.crop((0, max(0, top), img.width, min(img.height, bot)))
    crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
    out = []
    for a, b in _strips(crop, line_h * 2):
        buf = io.BytesIO()
        crop.crop((0, a, crop.width, b)).save(buf, format="PNG")
        txt = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "7", "-l", "eng"], input=buf.getvalue(),
                             capture_output=True, check=True).stdout.decode("utf-8", "replace").strip()
        if txt:
            out.append(txt)
    cache_dir.mkdir(parents=True, exist_ok=True)
    f.write_text("\n".join(out))
    return out
