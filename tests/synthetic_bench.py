#!/usr/bin/env python3
"""Synthetic OCR + rules benchmark (not a unit test: needs tesseract, takes a minute or two).

Renders fake recorded mortgages in the layouts the rules target, degrades them like a scan
(200 dpi, skew, noise, blur, JPEG), runs the real OCR + rules path and scores it against ground
truth. Lender names come from the real ACRIS party names in data/transactions.json; loan
officers and NMLS IDs are invented. This measures the code path, NOT real-world accuracy: real
scans have stamps, handwriting, odd layouts and form variants this can't reproduce.

    python tests/synthetic_bench.py [N]
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import extract  # noqa: E402
import images  # noqa: E402
import rules  # noqa: E402

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"
FIRST = ["Jane", "Robert", "Maria", "David", "Wei", "Aisha", "Michael", "Yosef", "Elena", "Kevin"]
LAST = ["Smith", "Rodriguez", "Chen", "Goldberg", "Okafor", "Murphy", "Kowalski", "Patel", "Levy", "Nguyen"]
FILLER = ("Borrower and Lender covenant and agree as follows. Borrower shall pay when due the principal of, and "
          "interest on, the debt evidenced by the Note and any prepayment charges and late charges due under the Note. ")


def page(lines, rng):
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    W, H = 1700, 2200  # 200 dpi letter
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    font = ImageFont.truetype(FONT, 25)
    y = 120
    for ln in lines:
        words, cur = ln.split(" "), ""
        for w in words:  # wrap
            if d.textlength(cur + " " + w, font=font) > W - 260:
                d.text((130, y), cur, fill=0, font=font)
                y += 36
                cur = w
            else:
                cur = (cur + " " + w).strip()
        d.text((130, y), cur, fill=0, font=font)
        y += 48
    img = img.rotate(rng.uniform(-2.0, 2.0), resample=Image.BICUBIC, fillcolor=255)
    img = img.filter(ImageFilter.GaussianBlur(rng.uniform(0.3, 0.9)))
    px = img.load()
    for _ in range(4000):  # speckle
        px[rng.randrange(W), rng.randrange(H)] = rng.choice((0, 255))
    return img


def make_doc(folder: Path, lender: str, rng: random.Random) -> dict:
    lo = f"{rng.choice(FIRST)} {rng.choice('ABCDEFGHJKLMNPRSTW')}. {rng.choice(LAST)}"
    lo_id, co_id = str(rng.randint(100000, 2999999)), str(rng.randint(1000, 999999))
    layout = rng.choice(["p1_block", "last_block", "cema_broker", "commercial", "p1_block_scrambled"])
    broker = "Empire State Mortgage Brokers Inc." if layout == "cema_broker" else None
    truth = {"lender_name": lender, "loan_officer_name": None if layout == "commercial" else lo,
             "loan_officer_nmls": None if layout == "commercial" else lo_id,
             "broker_name": broker, "layout": layout}
    if layout == "commercial":
        p1 = ["MORTGAGE, ASSIGNMENT OF LEASES AND RENTS AND SECURITY AGREEMENT",
              f"This MORTGAGE is made by 123 MAIN STREET LLC, as mortgagor, to {lender}, a New York limited liability company (\"Lender\").",
              FILLER * 3]
    else:
        title = "CONSOLIDATION, EXTENSION AND MODIFICATION AGREEMENT" if layout == "cema_broker" else "MORTGAGE"
        p1 = [title, "WORDS USED OFTEN IN THIS DOCUMENT",
              "(A) \"Security Instrument.\" This document, which is dated November 12, 2026, will be called the \"Security Instrument.\"",
              "(B) \"Borrower.\" JOHN DOE AND MARY DOE, whose address is 100 Main Street, Brooklyn, New York 11201, sometimes will be called \"Borrower\".",
              "(C) \"MERS\" is Mortgage Electronic Registration Systems, Inc. MERS is a separate corporation that is acting solely as a nominee for Lender and Lender's successors and assigns.",
              f"(D) \"Lender\" is {lender}. Lender is a corporation or association which exists under the laws of the United States.",
              FILLER * 2]
        block = ([f"Mortgage Broker: {broker} NMLS ID: {co_id}"] if broker else
                 [f"Loan Originator Organization: {lender} NMLS ID: {co_id}"]) + [f"Loan Originator: {lo} NMLS ID: {lo_id}"]
        if layout in ("p1_block", "cema_broker"):
            p1 = block + p1
        if layout == "p1_block_scrambled":
            p1 = p1[:1] + [f"Individual Loan Originator: {lo}", f"NMLS # {lo_id}",
                           f"Loan Originator Organization NMLS ID: {co_id}"] + p1[1:]
    total = rng.randint(6, 18)
    pages = [p1] + [[FILLER * 6] for _ in range(total - 2)]
    last = ["BY SIGNING BELOW, Borrower accepts and agrees to the terms and covenants contained in this Security Instrument.",
            "____________________ JOHN DOE", "____________________ MARY DOE"]
    if layout == "last_block":
        last += [f"Loan Originator Organization: {lender}", f"NMLS ID: {co_id}", f"Loan Originator: {lo}", f"NMLS ID: {lo_id}"]
    pages.append(last)
    folder.mkdir(parents=True)
    for i, lines in enumerate(pages, 1):
        page(lines, rng).save(folder / f"page-{i:03d}.jpg", quality=rng.randint(35, 70))
    return truth


def main(n: int):
    txns = json.loads((ROOT / "data" / "transactions.json").read_text())["transactions"]
    names = sorted({t["lender_raw"] for t in txns if t.get("lender_raw") and "2026-11-23" <= t["recorded_date"] <= "2026-11-30"})
    rng = random.Random(7)
    picks = rng.sample(names, min(n, len(names)))
    score = {"lender": 0, "lo_name": 0, "lo_nmls": 0, "broker": 0, "complete": 0, "needs_claude": 0}
    pages_total = pages_read = 0
    misses = []
    with tempfile.TemporaryDirectory() as tmp:
        src = images.LocalDropSource(Path(tmp))
        truths = {f"SYN{i:04d}": make_doc(Path(tmp) / f"SYN{i:04d}", lender, rng) for i, lender in enumerate(picks)}
        t0 = time.time()
        for doc_id, truth in truths.items():
            rec, _, _ = extract.ocr_and_rules(src, {"document_id": doc_id, "doc_type": "MTGE", "amount": 1.0,
                                                    "recorded_date": "2026-11-24",
                                                    # ACRIS lists a non-MERS lender party on ~80% of loans
                                                    "acris_lenders": [truth["lender_name"]] if rng.random() < 0.8 else []}, {}, {"company": [], "person": []})
            r = rec["result"]
            pages_total += rec["ocr"]["pages_total"]
            pages_read += len(rec["ocr"]["pages_ocred"])
            ok_l = rules.similarity(r["lender_name"] or "", truth["lender_name"]) >= 0.95
            ok_n = truth["loan_officer_name"] is None and r["loan_officer_name"] is None or \
                bool(r["loan_officer_name"]) and rules.similarity(r["loan_officer_name"], truth["loan_officer_name"] or "", True) >= 0.95
            ok_i = r["loan_officer_nmls"] == truth["loan_officer_nmls"]
            ok_b = (truth["broker_name"] is None) == (r["broker_name"] is None)
            score["lender"] += ok_l
            score["lo_name"] += ok_n
            score["lo_nmls"] += ok_i
            score["broker"] += ok_b
            score["complete"] += ok_l and ok_n and ok_i and ok_b
            score["needs_claude"] += rec["status"] != "done"
            if not (ok_l and ok_n and ok_i and ok_b):
                misses.append((truth["layout"], truth["lender_name"], r["lender_name"], truth["loan_officer_name"],
                               r["loan_officer_name"], truth["loan_officer_nmls"], r["loan_officer_nmls"], rec["status"], rec["why"]))
        secs = time.time() - t0
    N = len(picks)
    print(f"\nSYNTHETIC benchmark, {N} documents ({secs:.0f}s, {secs / N:.1f}s/doc)")
    for k, v in score.items():
        print(f"  {k:13} {v:>3}/{N}  {100 * v / N:5.1f}%")
    print(f"  pages OCR'd   {pages_read}/{pages_total} ({pages_read / N:.1f} per doc)")
    for m in misses:
        print("  MISS", m)


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 40)
