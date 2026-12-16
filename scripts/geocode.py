"""Geocode Brooklyn BBLs: PLUTO lat/lon by BBL, condo-unit fallback, optional NYC Geoclient.

Results are cached in data/geocache.json so each BBL is looked up once.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

import acris

CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "geocache.json"
GEOCLIENT_KEY = os.environ.get("NYC_GEOCLIENT_KEY")  # optional: api-portal.nyc.gov subscription key
GEOCLIENT_URL = "https://api.nyc.gov/geo/geoclient/v2/bbl.json"


def _addr(s: str | None) -> str:
    s = (s or "").upper()
    s = re.sub(r"\b(\d+)(ST|ND|RD|TH)\b", r"\1", s)
    for a, b in (("STREET", "ST"), ("AVENUE", "AV"), ("AVE", "AV"), ("PLACE", "PL"), ("ROAD", "RD"),
                 ("BOULEVARD", "BLVD"), ("PARKWAY", "PKWY"), ("EAST", "E"), ("WEST", "W"),
                 ("NORTH", "N"), ("SOUTH", "S"), ("COURT", "CT"), ("DRIVE", "DR"), ("LANE", "LN")):
        s = re.sub(rf"\b{a}\b", b, s)
    return re.sub(r"[^A-Z0-9]", "", s)


def _load() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text())
    except FileNotFoundError:
        return {}


def _pt(row) -> list | None:
    try:
        return [round(float(row["latitude"]), 6), round(float(row["longitude"]), 6)]
    except (KeyError, TypeError, ValueError):
        return None


def _geoclient(block: str, lot: str) -> list | None:
    if not GEOCLIENT_KEY:
        return None
    url = GEOCLIENT_URL + "?" + urllib.parse.urlencode({"borough": "brooklyn", "block": block, "lot": lot})
    req = urllib.request.Request(url, headers={"Ocp-Apim-Subscription-Key": GEOCLIENT_KEY})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            b = json.load(r).get("bbl", {})
        if b.get("latitudeInternalLabel"):
            return [float(b["latitudeInternalLabel"]), float(b["longitudeInternalLabel"])]
    except Exception:
        return None
    return None


def geocode(lots: dict[str, dict]) -> dict[str, dict]:
    """lots: {bbl: {block, lot, address}} -> {bbl: {lat, lon, source}} (missing if unknown)."""
    cache = _load()
    todo = [b for b in lots if b not in cache]
    if todo:
        found = {}
        for group in acris.chunks(todo, acris.BATCH_SIZE):
            for row in acris.query(acris.PLUTO, acris.in_clause("bbl", group),
                                   select="bbl,latitude,longitude", order="bbl"):
                pt = _pt(row)
                if pt:
                    found[str(row["bbl"]).split(".")[0]] = pt
        for b in todo:
            if b in found:
                cache[b] = {"lat": found[b][0], "lon": found[b][1], "source": "pluto"}

        # Condo units (ACRIS lots 1001+) live in PLUTO under the billing lot (75xx).
        misses = [b for b in todo if b not in cache]
        blocks = sorted({lots[b]["block"] for b in misses})
        block_rows: dict[str, list] = {}
        for group in acris.chunks(blocks, 20):
            where = f"borough='BK' AND {acris.in_clause('block', [str(int(x)) for x in group])}"
            for row in acris.query(acris.PLUTO, where, select="bbl,block,lot,address,latitude,longitude",
                                   order="bbl"):
                block_rows.setdefault(str(int(row["block"])), []).append(row)
        for b in misses:
            info = lots[b]
            rows = [r for r in block_rows.get(str(int(info["block"])), []) if _pt(r)]
            want = _addr(info.get("address"))
            hit = next((r for r in rows if want and _addr(r.get("address")) == want), None)
            source = "pluto-address"
            if hit is None:
                billing = [r for r in rows if int(float(r["lot"])) >= 7501]
                if len(billing) == 1:
                    hit, source = billing[0], "pluto-condo"
            pt = _pt(hit) if hit else _geoclient(info["block"], info["lot"])
            if hit is None and pt:
                source = "geoclient"
            if pt is None and rows:  # last resort: block centroid
                pts = [_pt(r) for r in rows]
                pt = [round(sum(p[0] for p in pts) / len(pts), 6), round(sum(p[1] for p in pts) / len(pts), 6)]
                source = "block-centroid"
            cache[b] = {"lat": pt[0], "lon": pt[1], "source": source} if pt else None
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(cache, sort_keys=True, indent=0))
    return {b: cache[b] for b in lots if cache.get(b)}
