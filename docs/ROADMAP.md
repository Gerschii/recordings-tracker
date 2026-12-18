# Recordings tracker: how it works and where it can go

## Who does what

| Part | Job | Cost |
|---|---|---|
| **NYC open data (ACRIS on data.cityofnewyork.us)** | Every recorded mortgage, deed, satisfaction and co-op filing in Brooklyn: dates, amounts, parties, block/lot | Free |
| **GitHub Actions** (runs at 7 a.m. ET) | Pulls new ACRIS records, works out purchase/refi/HELOC, reads the PDFs, rebuilds the site | Free (public repository) |
| **Your assistant** | Downloads mortgage PDFs one at a time from the ACRIS viewer, as listed in `data/review/pdfs_still_needed.csv`, and drops zips in the Google Drive folder | Their time |
| **Google Drive folder** | Hand-off point for the zips; the 7 a.m. run picks up new ones | Free |
| **Tesseract OCR + rules** (inside GitHub) | Reads each PDF: real lender, loan officer, broker, LLC signer, title agent, rate, term, ARM, program, prepayment penalty | Free |
| **GitHub Pages** | Hosts the dashboard | Free |
| **Claude (this chat)** | Builds and fixes the code. Not part of the daily run | Your Claude plan, only while we work |
| **Claude API** | Optional fallback for hard-to-read documents. Off (no key) | $0 now |

### Why so few Claude tokens
The daily work is ordinary code running on GitHub's servers: the ACRIS pull, free Tesseract OCR and pattern rules. No AI model is called per document, so a thousand PDFs cost the same as ten: nothing. Claude is only used here, in this chat, to write and change that code. The Claude API fallback is switched off. If it were turned on, it would use the cheapest model (Haiku), send only the cropped page that matters, use half-price batch requests, and stop after 50 documents a run.

## Speed

Measured: about 40 CPU-seconds of OCR per mortgage PDF (an average of 18 pages read).

| Setup | Time for 1,000 PDFs |
|---|---|
| One GitHub job, 4 cores (before) | ~3 hours |
| **16 parallel GitHub jobs (now)** | **~10–12 minutes** |
| 20 parallel jobs (GitHub's free limit) + reading fewer pages | ~5 minutes |

The limit is now how fast PDFs can be downloaded, not how fast they're read. The first batch was 327 PDFs downloaded overnight. Every PDF that arrives is read by the next 7 a.m. run.

Each job only reads its share of the documents (`OCR_SHARD=i/16`). A merge job combines the results and publishes them.

## What's read from each PDF (decided before the big scanning run)

| Field | Where it's found | Why it's useful |
|---|---|---|
| Real lender (when ACRIS shows only MERS) | Mortgage page 1 | Lender market share |
| Loan officer + NMLS | Page 1 / signature page | LO production rankings |
| Broker (Loan Originator Organization) | Page 1 / signature page | Broker rankings |
| LLC / corporate signer | Signature page, notary block | The person behind an LLC |
| Title / closing agent | ACRIS cover page ("Presenter") | Title agency rankings, referral sources |
| Interest rate | CEMA consolidated note, ARM riders | Rate tracking; refinance prospects |
| Term / maturity | Note / mortgage definitions | 30 vs 15 years, balloons |
| Adjustable rate, interest-only, balloon | Riders, note | Product mix; ARM reset dates |
| FHA / VA / reverse / credit line | Mortgage text | Program mix by lender and LO |
| 1-4 family rider | Rider titles | Investor / rental loans |
| **Prepayment penalty** (period and charge, e.g. 5-4-3-2-1% for 5 yr) | Prepayment rider | DSCR/investor lending; when a loan becomes free to refinance |

## What lender intelligence tools offer, and what this can do

Lender intelligence tools and mortgage CRMs are built on the same public recordings. What they offer:

1. **Loan officer production**: units, volume, purchase %, average loan, program mix, ranked and trended. *(Have it; fills in as PDFs are read.)*
2. **Loan officer moves**: an LO whose loans start showing a different company is a recruiting signal. *(Can add: compare an LO's company month to month.)*
3. **Lender and broker market share** by neighborhood and over time. *(Have share; neighborhood view can be added from the map data.)*
4. **Title / attorney relationships**: which title agents and lenders work together. *(Can add: cross-table from the presenter field.)*
5. **Refinance and marketing prospects**: owners with high-rate loans, ARMs nearing reset, prepayment penalties about to expire, balloons coming due. *(Possible once rates, terms and penalties are read; needs a prospects view.)*
6. **Cash buyers and free-and-clear owners**: deeds with no mortgage. *(Can add to the ACRIS pull: deeds with no matching mortgage.)*
7. **Investor activity**: LLC borrowers, 1-4 family riders, prepayment penalties, repeat buyers. *(Have the pieces.)*
8. **Alerts**: email when a watched lender, LO or address records something. *(Can add to the daily run.)*

## The whole United States: is it doable?

**Computing power is not the problem.** Parallel GitHub jobs (or cheap cloud machines) can read hundreds of thousands of PDFs a day. **Getting the data is the problem.**

- **No national public feed exists.** Mortgages are recorded in about 3,600 county offices, and NYC's ACRIS open data is unusual. A handful of large counties publish something similar; most offer only a search website, and many charge per page for images.
- **Free national data that does exist:** the federal **HMDA** dataset (CFPB) lists nearly every US mortgage each year, with lender, amount, interest rate, loan type, purpose and census tract. It has no names or addresses, and it comes out about 9 months after year end. It's enough for national lender market share and rate comparisons, but not loan officers.
- **Loan officers nationally** come only from the recorded documents themselves (the NMLS ID printed on the mortgage). That means downloading the document images county by county.

**A realistic path:**
1. **All of NYC now.** Queens, Manhattan, Bronx and Staten Island use the same ACRIS feed. It's one setting, with no new code.
2. **National market share from HMDA** (free, annual) as its own dashboard tab.
3. **County by county**: pick target counties, check whether each has open data or only a search website, and add an adapter for each. Document images would come the same way as here, downloaded one at a time by people, then read by the parallel OCR jobs.

The bottleneck nationally is document downloads per day, not reading speed. Plan the people side accordingly: about 300 documents per assistant per day.
