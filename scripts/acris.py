"""Minimal Socrata client for NYC ACRIS open data (stdlib only)."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://data.cityofnewyork.us/resource"
MASTER = "bnx9-e6tj"
LEGALS = "8h5j-fqxa"
PARTIES = "636b-3b5g"
PLUTO = "64uk-42ks"

PAGE_SIZE = int(os.environ.get("SOCRATA_PAGE_SIZE", "100"))
BATCH_SIZE = 40  # document_ids per IN (...) clause, keeps URLs short
APP_TOKEN = os.environ.get("SOCRATA_APP_TOKEN")  # optional, raises rate limits

_request_count = 0


def request_count() -> int:
    return _request_count


def _get(dataset: str, params: dict, retries: int = 9) -> list[dict]:
    global _request_count
    url = f"{BASE}/{dataset}.json?" + urllib.parse.urlencode(params)
    headers = {"Accept": "application/json", "User-Agent": "recordings-tracker/1.0"}
    if APP_TOKEN:
        headers["X-App-Token"] = APP_TOKEN
    delay = 2.0
    for attempt in range(retries):
        try:
            _request_count += 1
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=90) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            code = getattr(e, "code", None)
            if code is not None and code < 500 and code != 429:
                body = e.read().decode("utf-8", "replace")[:500] if hasattr(e, "read") else ""
                raise RuntimeError(f"Socrata {code} for {url}: {body}") from e
            if attempt == retries - 1:
                raise
            time.sleep(delay)
            delay *= 2
    return []


def query(dataset: str, where: str, select: str | None = None, order: str = "document_id") -> list[dict]:
    """Fetch every row matching `where`, paging with $limit/$offset."""
    rows: list[dict] = []
    offset = 0
    while True:
        params = {"$where": where, "$order": order, "$limit": PAGE_SIZE, "$offset": offset}
        if select:
            params["$select"] = select
        page = _get(dataset, params)
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        offset += PAGE_SIZE


def quote(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def in_clause(field: str, values) -> str:
    return f"{field} in({','.join(quote(v) for v in values)})"


def chunks(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def by_document_ids(dataset: str, ids, extra_where: str | None = None, select: str | None = None,
                    batch: int = BATCH_SIZE) -> list[dict]:
    rows: list[dict] = []
    for group in chunks(sorted(set(ids)), batch):
        where = in_clause("document_id", group)
        if extra_where:
            where = f"({where}) AND ({extra_where})"
        rows.extend(query(dataset, where, select=select))
    return rows
