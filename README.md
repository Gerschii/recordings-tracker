# Brooklyn recorded mortgages tracker

A daily tracker of mortgages recorded against Brooklyn property, built from NYC ACRIS open data.
It's plain Python (standard library only) plus one static HTML page, with no server.

```
scripts/pull.py        pipeline: fetch → join → group → classify → geocode → save
scripts/acris.py       Socrata client ($limit/$offset paging, 40-id batches, retries)
scripts/classify.py    grouping + loan-purpose rules (pure functions, unit tested)
scripts/lenders.py     lender name normalization + MERS detection
scripts/geocode.py     PLUTO lat/lon by BBL, condo fallback, optional NYC Geoclient
scripts/phase2_ocr.py  phase-2 hooks: mortgage image → OCR → loan officer / NMLS / broker / true lender
data/transactions.json output the dashboard reads
data/transactions.db   same data in SQLite (tables: transactions, documents, meta)
data/geocache.json     BBL → lat/lon cache
data/lender_aliases.json  regex → display name, edit to merge more lender variants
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
   - **Modification** overrides everything except Purchase. It applies when:
     - a document is dated more than 365 days before it was recorded, or
     - the loan amount has cents, or
     - the loan amount is $0.

     CEMA consolidated amounts usually have cents (unpaid principal plus gap), so the cents rule is skipped for CEMAs that have a gap mortgage.
   - Every transaction gets a `purpose_note` saying why it was classified that way. The dashboard shows it on hover.
5. **Lender.** The lender is the first party-2 name on the primary document that isn't a MERS variant. `mers: true` means MERS was listed. Names are normalized into a `lender_key`, which strips punctuation, N.A./NA/National Association, LLC/Inc/Corp, "its successors and/or assigns", and anything after d/b/a. `data/lender_aliases.json` then merges known brands. When MERS is the only lender party, the lender is empty until phase 2 fills `ocr.true_lender`.
6. **Geocode.** The pipeline looks up PLUTO by BBL. Condo units (ACRIS lots 1001 and up) aren't in PLUTO, which uses billing lots (7501 and up), so the fallback order is:
   1. Match on the same block by address.
   2. The block's only condo billing lot.
   3. Geoclient, if a key is set.
   4. The block centroid.

   `geo_source` records which method was used.

## Automation

`.github/workflows/daily.yml` runs at 7:00 New York time. GitHub cron uses UTC, so it schedules both 11:00 and 12:00 UTC and skips whichever one isn't 7am in New York. Each run tests, pulls, commits `data/`, and deploys `site/` plus `data/transactions.json` to GitHub Pages. A push that changes `site/` redeploys without pulling. You can also run it by hand (**Actions → Daily ACRIS pull → Run workflow**) with an optional `since` date for a backfill.

One-time setup:
- Under **Settings → Pages**, set Source to **GitHub Actions**.
- Optionally, under **Settings → Secrets → Actions**, add `SOCRATA_APP_TOKEN` and `NYC_GEOCLIENT_KEY`.

## Phase 2: OCR of the recorded mortgage

`scripts/phase2_ocr.py` is wired in already. `python scripts/pull.py --ocr` calls `enrich(txn)` for every transaction whose `ocr` is null and stores the result under `ocr`:

```json
{"loan_officer", "loan_officer_nmls", "company_nmls", "broker", "true_lender", "source_doc"}
```

- **Done:** `parse_page1(text)` extracts these fields from page-1 OCR text, including the uniform-instrument `"Lender" is …` clause that names the true lender on MERS loans. It's unit tested.
- **To do:** `fetch_page_image()` (download page 1 of the ACRIS document image) and `ocr_image()` (for example, Tesseract).
- **Already handled:** stored OCR results survive upserts. The SQLite `transactions` table has OCR columns. The dashboard falls back to `ocr.true_lender` when the lender is MERS-only.
