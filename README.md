# Brooklyn recorded mortgages tracker

A daily tracker of mortgages recorded against Brooklyn property, built from NYC ACRIS open data.
Phase 1 is plain Python (standard library only) plus one static HTML page, with no server. Phase 2 (document extraction) adds Tesseract and `requirements.txt`.

```
scripts/pull.py        pipeline: fetch → join → group → classify → geocode → save
scripts/acris.py       Socrata client ($limit/$offset paging, 40-id batches, retries)
scripts/classify.py    grouping + loan-purpose rules (pure functions, unit tested)
scripts/lenders.py     lender name normalization + MERS detection
scripts/geocode.py     PLUTO lat/lon by BBL, condo fallback, optional NYC Geoclient
scripts/extract.py     phase 2: OCR + rules → NMLS check → Claude batch for leftovers → run log
scripts/images.py      page-image sources (local drop folder; subscription feed stub)
scripts/ocr.py         preprocess (grayscale, 300 dpi, deskew) + Tesseract, cached per page
scripts/rules.py       regex parser for the lender / broker / loan-officer blocks, fuzzy match, NMLS verify
scripts/claude_batch.py  Message Batches requests on cropped blocks, prompt caching, cost
scripts/entities.py    canonical lender / broker / LO names, needs-review reasons
data/transactions.json output the dashboard reads
data/transactions.db   same data in SQLite (tables: transactions, documents, meta)
data/geocache.json     BBL → lat/lon cache
data/aliases.json      regex → display name per role (lenders, brokers, loan_officers)
data/nmls/<id>.json    NMLS Consumer Access lookups, cached forever (filled by hand, see below)
data/extractions/      one JSON per document: fields, verification, OCR stats, Claude usage
data/run_log.json      per-run stats: processed, % solved by OCR+rules, % verified, Claude docs/tokens/cost
data/needs_review.csv  low confidence, missing lender, NMLS name mismatch, over the Claude cap
site/index.html        static dashboard
```

## Run it

```bash
python scripts/pull.py                  # incremental: last stored recorded date minus 7 days
python scripts/pull.py --days 90        # first run with no stored data (default 45 days)
python scripts/pull.py --since 2026-09-01
python -m unittest discover -s tests
python -m http.server -d . 8000         # then open http://localhost:8000/site/
```

Optional environment variables:
- `SOCRATA_APP_TOKEN` raises Socrata rate limits.
- `NYC_GEOCLIENT_KEY` is a Geoclient subscription key from the NYC API portal. It's used only for lots PLUTO can't place.
- `SOCRATA_PAGE_SIZE` defaults to 100.

## Data sources

| Dataset | ID | Used for |
|---|---|---|
| ACRIS Real Property Master | `bnx9-e6tj` | doc type, amounts, document and recorded dates |
| ACRIS Real Property Legals | `8h5j-fqxa` | borough, block, lot, address, unit, property type |
| ACRIS Real Property Parties | `636b-3b5g` | borrower (party 1) and lender (party 2) |
| PLUTO | `64uk-42ks` | lot lat/lon for the map |

Brooklyn is selected with `Legals.borough = 3`. `Master.recorded_borough` is where the document was recorded, which isn't always where the property is, so the pipeline doesn't use it.

## How a run works

1. **Window.** It pulls MTGE, AGMT, SAT and DEED documents recorded since the last stored recorded date minus 7 days. ACRIS lags about 2 weeks and backfills, so the overlap catches late arrivals. Results are upserted by `document_id`: a new transaction replaces any stored one that shares a document.
2. **Join.** For the window's documents it queries Legals (Brooklyn only) in batches of 40 IDs, then Parties for the Brooklyn MTGE/AGMT documents.
3. **Group.** MTGE and AGMT documents that share a block-lot and recorded date become one transaction. Documents covering several lots are unioned together.
   - With a CEMA (an AGMT with an amount), the loan amount is the AGMT's consolidated amount and the new money is the gap MTGE.
   - Without one, the loan amount is the sum of the MTGEs.
4. **Purpose.**
   - **Purchase:** a DEED is recorded on the same block-lot within 30 days of the loan. The search covers the window first, then the lot history. The deed amount is stored as the price. A deed under $1,000 (a $0 or $10 transfer) still counts as a purchase, but no price is stored.
   - Otherwise the pipeline loads the lot's history (Legals by block and lot, then Master). It takes the most recent earlier MTGE/AGMT with an amount, recorded on or after the last DEED:
     - No prior lien: **Cash-out (free & clear)**.
     - CEMA with a gap over 15% of the prior lien: **Cash-out CEMA**. Otherwise **Rate/term CEMA**.
     - Prior lien satisfied (a SAT recorded on or after it) and new loan over 110% of it: **Cash-out refi**. Otherwise **Rate/term refi**.
     - Prior lien still open and new loan smaller: **HELOC / 2nd lien**. If the prior is open and the new loan is the same size or larger, the payoff SAT probably hasn't been recorded yet, so the 110% rule applies. Each run rechecks loans from the last 60 days whose prior lien was still open.
   - **$0 instruments** come first:
     - A $0 agreement (AGMT) whose lender side isn't MERS or a lender-like name is **not a loan** (regulatory, easement, DOT, condo or development agreement) and is dropped.
     - A $0 agreement with a lender, filed in the same package as an assignment (ASST) of the old mortgage, is a **Rate/term CEMA** with no new money.
     - A $0 agreement with a lender otherwise is a **Modification**.
     - A $0 mortgage (MTGE) is usually a credit line or an assistance loan, so it counts as **HELOC / 2nd lien**.

     A CEMA, cents in the loan amount, or a document dated long before it was recorded never make a loan a modification. A late recording is only noted in `purpose_note`.
   - Every transaction gets a `purpose_note` saying why it was classified that way. The dashboard shows it on hover.
   - **Co-ops** (`scripts/coops.py`). A co-op loan is filed as an "Initial Co-op UCC1" (doc type `INIC`) in the ACRIS Personal Property datasets (`sv7x-dduq`, `uqqa-hym2`, `nbbg-wtuz`); the sale is a transfer tax return (`RPTT` or `RPTT&RET`) in the Real Property datasets, with the price as its amount.
     - A co-op loan is a **Purchase** when an RPTT for the same building and apartment is recorded up to 150 days before the UCC1 or 30 days after it (up to a year before when the buyer has the borrower's name and the price isn't nominal). Without an apartment number the names must match. Otherwise it is a **Co-op refi**.
     - A UCC1 states no loan amount, so co-op loans show "not stated" and add nothing to volume.
     - Each run rechecks co-op refis from the last 60 days, since the RPTT can be recorded after the UCC1.
5. **Lender.** The lender is the first party-2 name on the primary document that isn't a MERS variant. `mers: true` means MERS was listed. Names are normalized into a `lender_key`, which strips punctuation, N.A./NA/National Association, LLC/Inc/Corp, "its successors and/or assigns", and anything after d/b/a. `data/aliases.json` then merges known brands. When phase 2 has read the document, its lender replaces the party name; otherwise the dashboard labels the lender "ACRIS party".
6. **Geocode.** The pipeline looks up PLUTO by BBL. Condo units (ACRIS lots 1001 and up) aren't in PLUTO, which uses billing lots (7501 and up), so the fallback order is:
   1. Match on the same block by address.
   2. The block's only condo billing lot.
   3. Geoclient, if a key is set.
   4. The block centroid.

   `geo_source` records which method was used.

## Automation

`.github/workflows/daily.yml` runs at 7:00 New York time. After the pull, an `extract` job runs phase 2. GitHub cron uses UTC, so it schedules both 11:00 and 12:00 UTC and skips whichever one isn't 7am in New York. Each run tests, pulls, commits `data/`, and deploys `site/` plus `data/transactions.json` to GitHub Pages. A push that changes `site/` redeploys without pulling. You can also run it by hand (**Actions → Daily ACRIS pull → Run workflow**) with an optional `since` date for a backfill.

One-time setup:
- Under **Settings → Pages**, set Source to **GitHub Actions**.
- Optionally, under **Settings → Secrets → Actions**, add `SOCRATA_APP_TOKEN`, `NYC_GEOCLIENT_KEY` and `ANTHROPIC_API_KEY` (phase-2 fallback).

## Phase 2: lender, broker and loan officer from the document

`python scripts/extract.py` runs after the daily pull, as its own job. It handles every MTGE and AGMT the pull stored and skips any document already extracted.

### Where the page images come from

ACRIS's bandwidth policy denies access to automated scripts that capture data from the site, and points bulk users to the City Register's subscription data service (212-487-6300). This project doesn't scrape the ACRIS document viewer. Images come from an `IMAGE_SOURCE`:

- `local` (default): files in `data/images/<document_id>/` — `page-1.png`, `page-2.tif`, …, or one multi-page `.pdf` / `.tif`. `data/review/sample_manifest.csv` lists the Nov 23–30 sample documents and the folder each one goes in.
- `subscription`: a stub in `scripts/images.py` with the contract documented, for a City Register feed.

Images and OCR text live in `data/images/` (git-ignored, kept in the Actions cache). Only the extracted results are committed.

### Steps for each document (cheapest first)

1. **OCR.** Page 1 is preprocessed (grayscale, 300 dpi, deskew) and run through Tesseract. More pages are read only if the lender or the NMLS block isn't found yet: the last 3 pages, then page 2 onward. Each page's OCR is cached and never redone.
2. **Rules.** Regexes for the Fannie/Freddie security instrument and the NY CEMA forms:
   - Lender: the text after `"Lender" is` up to "Lender is a …" / "organized and existing …".
   - Broker: "Loan Originator Organization" or "Mortgage Broker", name and NMLS ID. When it's the lender itself, its NMLS becomes the lender's NMLS.
   - Loan officer: "(Individual) Loan Originator", name and NMLS ID.
   - MERS is ignored (nominee only). Names within 0.90 similarity of a known name (aliases, NMLS cache) are corrected to it.
3. **NMLS check.** A role is *verified* only when its NMLS ID is in `data/nmls/` and the official name matches the document (≥ 0.85). The official name becomes the final value. A different name is a *mismatch* and goes to review.
4. **Claude, only for leftovers.** A document goes to Claude only if the lender isn't found, an NMLS/originator block was seen but not parsed, or a name mismatches its NMLS record. It sends crops of just the lender and NMLS blocks (≤ 1500 px wide) with the OCR text as a hint, through the Message Batches API (half price) with the instructions cached. `claude-haiku-5-5` first; empty or low-confidence results go to `claude-sonnet-5-5` in the next batch, then to review. At most `MAX_CLAUDE_DOCS_PER_RUN` documents (default 50) are sent per run; the rest wait in the review list. Batches are collected on the next run.

An ID that isn't in `data/nmls/` yet leaves the role *unverified*. That alone doesn't send the document to Claude, because Claude can't check NMLS either.

### NMLS cache

NMLS Consumer Access is behind a Cloudflare check that blocks scripts, so lookups are manual and permanent:

```bash
python scripts/entities.py --missing    # NMLS IDs seen in documents with no cache file, with their lookup URLs
```

Save each result as `data/nmls/<id>.json` (format in `data/nmls/README.md`). The next run verifies every document with that ID; no OCR or Claude call is repeated.

### Commands

```bash
python scripts/extract.py --no-claude --from 2026-11-23 --to 2026-11-30   # OCR + rules only, prints the hit rate
python scripts/extract.py                                                  # full run (Claude if ANTHROPIC_API_KEY is set)
python scripts/extract.py --apply-only                                     # rebuild outputs after editing aliases or data/nmls
python scripts/extract.py --manifest                                       # rewrite the sample manifest
python tests/synthetic_bench.py 40                                         # parser check on rendered fake documents
```

Settings: `ANTHROPIC_API_KEY` (Actions secret; without it the run is OCR + rules only), `MAX_CLAUDE_DOCS_PER_RUN` and `IMAGE_SOURCE` (Actions variables).

### Report

Each run appends to `data/run_log.json`: documents processed, % solved by OCR + rules, % of lenders verified, pages OCR'd, documents sent to Claude, tokens and cost. The dashboard shows "% verified", broker and loan-officer leaderboards, clickable broker/LO columns and the needs-review list.
