# Congress disclosure data

The `congress` competitor (PLAN §4 "Congress mirror", story S15) mirrors trades
that members of Congress disclose. This page records which sources were checked
for S14, what each one returned, the source chosen, and what the code in
`marketdata/congress/` stores.

All checks ran on **2026-11-28** (about 19:22 to 19:40 UTC) with plain `curl`
or the app's own client. Every request sent the fixed, honest User-Agent
`Market2027/1.0 (personal research)` (`marketdata/congress/base.py`
`USER_AGENT`). No browser User-Agent, headless browser, JS execution, challenge
solving, cookie replay or proxy was used, and no form was submitted.

## Summary

| Source | Result | Free | Usable |
|---|---|---|---|
| Capitol Trades | HTTP 429 Vercel bot challenge on every page | site is free | no: passing the challenge needs a browser |
| House Clerk (official) | HTTP 200 index zip and PTR PDFs | yes | **yes, recommended** |
| Senate eFD (official) | search needs a legal agreement form | yes | not without the owner's agreement |
| House/Senate Stock Watcher | HTTP 403 `AccessDenied` | was free | no: gone |
| Commercial APIs (Finnhub, Quiver, FMP) | keyed, paid tiers | no | out of scope (paid) |

## Capitol Trades (the old scraper's source)

The old app's `congress_data.py` sent a spoofed Chrome User-Agent and fell back
to headless Playwright. Neither was run. Its request pattern was repeated with
the honest User-Agent only.

Requested:
- `https://www.capitoltrades.com/robots.txt`
- `https://www.capitoltrades.com/trades?pageSize=12`
- `https://www.capitoltrades.com/trades?politician=P000197&pageSize=50&sortBy=-pubDate`
  (the old scraper's trades URL)
- `https://www.capitoltrades.com/politicians?sortBy=-volume&pageSize=20`
  (the old scraper's politician list)
- `https://www.capitoltrades.com/terms-of-use` and `https://www.capitoltrades.com/terms`

Every one, robots.txt included, returned the same bot challenge:

```text
HTTP/2 429
server: Vercel
x-vercel-mitigated: challenge
<title>Vercel Security Checkpoint</title>
Enable JavaScript to continue
```

- Robots: unknown. `robots.txt` itself is behind the challenge (HTTP 429).
- Terms: unknown. Both terms URLs are behind the challenge.
- Cost: the website is free to view in a browser; there is no public API.
- Delay: unknown (no data reached). It republishes the official filings, so it
  can be no faster than they are.
- Verdict: **not usable.** Getting past a JavaScript challenge needs a browser
  or JS emulation, which story S14 forbids. The old scraper cannot work as
  written and must not be reused.

## House Clerk financial disclosures (official, recommended)

The Clerk of the House publishes every disclosure filed by members. Periodic
transaction reports (PTRs, `FilingType` `P`) are the STOCK Act trade reports.

Requested:
- `https://disclosures-clerk.house.gov/robots.txt`: HTTP 404, **no robots.txt**.
- `https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026FD.zip`:
  HTTP 200, `content-type: application/x-zip-compressed`, 66,822 bytes,
  `last-modified: Fri, 27 Nov 2026 14:00:29 GMT`. It holds `2026FD.xml`
  (506,485 bytes) and `2026FD.txt`, both dated 2026-11-27 09:00.
- `https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2025FD.zip`:
  HTTP 200, 107,497 bytes, the same `last-modified`.
- `https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/<DocID>.pdf`:
  HTTP 200, `application/pdf`, for 58 PTRs (the 46 newest, then 12 more that
  the reviews found hard to parse), among them electronic `20036875`
  (3 pages, 12 rows), `20036891` (1 page), `20036848`, and paper `9116403`
  (2 pages, scanned image, no text).
- `https://disclosures-clerk.house.gov/FinancialDisclosure/ViewSearch`: HTTP
  200, the search page with the terms below.

The index XML is `<FinancialDisclosure><Member>` rows with `Prefix, Last,
First, Suffix, FilingType, StateDst, Year, FilingDate (M/D/YYYY), DocID`. The
2026 index has 1,880 rows, 483 of them `P`. 425 have 8-digit DocIDs starting
with `2` (filed electronically, with text). **58 (12.0%) have 7-digit DocIDs
starting with `8` or `9`: paper filings, scanned, with no text.** In the 60-day
window on 2026-11-28 there were 80 PTRs, 11 of them paper. The 2025 index has
515 PTRs, 66 paper.

Electronic PTR text (via `pypdf`) is one table: an optional ID column (a
10-digit number some filers fill in, mostly on amendments; dropped), owner
(`SP` spouse, `JT` joint, `DC` dependent child, blank for the member), asset
with `(TICKER)` and an
`[XX]` asset type code, transaction type, transaction date, notification date
and an amount range, followed by `Filing Status`, `Subholding Of`,
`Description`, `Comments` or `Location` lines. The bold labels come out of the
PDF as the first letter and NUL characters (`F\0\0\0\0\0 S\0\0\0\0\0: New`);
the parser reads both forms.

How the parser reads the text (`marketdata/congress/house.py`):
- Lines are pypdf's, in its order. `pdf_text` adds a blank line wherever the
  next line starts more than 20 points (`BLOCK_GAP`) lower on the page. In the
  PDFs checked a wrapped line is 10.5 to 12.7 points below the one before, and
  the next row starts 26.2 or more points below its last label line, so the
  blank line marks where a row's block ends.
- A line after a label line, in the same block, continues that label (a
  wrapped description). If such a line holds an `[XX]` asset code, the filing is
  `parse_error` rather than a guess. A blank line just before the page footer
  (`Filing ID #...`) does not end the block.
- A label can also wrap across a page break (`20034099`). When a label is open
  at a page break, the first block after the repeated header (up to the next
  blank line or label line) is that label's tail if it has no `[XX]` asset
  code, and rows if it has one: a row's first block always holds its code. A
  block with no code but a type and two dates could be either, so the filing is
  then `parse_error`.
- A row can wrap its asset name and its amount, and a page break can split a
  row: its type, dates and the amount's low half then sit in the middle of the
  asset name, and the high half after the asset code. Both are put back
  together.

Real records, stored by `scripts/import_congress.py --db <scratch>/congress.db
--limit 5` (the run's output, then the stored fields):

```text
import house_clerk: fetched 5 PDFs; new filings: 5 parsed, 0 paper, 0 parse_error; 195 new transactions; 0 conflicts; 0 errors
newest stored transactions (10):
  Kevin Hern (OK01) ROK partial_sale traded 2026-11-17 filed 2026-11-24 $50,001-$100,000
  Kevin Hern (OK01) ROK partial_sale traded 2026-11-17 filed 2026-11-24 $50,001-$100,000
  Kevin Hern (OK01) CMI partial_sale traded 2026-11-16 filed 2026-11-24 $15,001-$50,000
  Kevin Hern (OK01) ROK partial_sale traded 2026-11-16 filed 2026-11-24 $100,001-$250,000
  Kevin Hern (OK01) ACLLY sale traded 2026-11-10 filed 2026-11-24 $1,001-$15,000
  Kevin Hern (OK01) ETN partial_sale traded 2026-11-10 filed 2026-11-24 $15,001-$50,000
  Kevin Hern (OK01) PSX partial_sale traded 2026-11-10 filed 2026-11-24 $15,001-$50,000
  Kevin Hern (OK01) STX partial_sale traded 2026-11-10 filed 2026-11-24 $15,001-$50,000
  Kevin Hern (OK01) ASML partial_sale traded 2026-11-09 filed 2026-11-24 $15,001-$50,000
  Kevin Hern (OK01) INTC partial_sale traded 2026-11-09 filed 2026-11-24 $15,001-$50,000
```

| doc_id | row | owner | asset_name | ticker | asset_type | type | traded | notified | low | high | status | description |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 20036875 | 8 | JT | Rockwell Automation, Inc. Common Stock | ROK | ST | partial_sale | 2026-11-17 | 2026-11-19 | 50001 | 100000 | New | |
| 20036875 | 9 | JT | Rockwell Automation, Inc. Common Stock | ROK | ST | partial_sale | 2026-11-17 | 2026-11-19 | 50001 | 100000 | New | |
| 20036875 | 11 | JT | ROYAL BK CDA MTN ZERO CPN 0.00000% 01/10/2031 | | CS | sale | 2026-10-27 | 2026-11-19 | 250001 | 500000 | New | Royal Bank of Canada Note |
| 20036891 | 1 | SP | Apple Inc. - Common Stock | AAPL | ST | purchase | 2026-11-16 | 2026-11-21 | 1001 | 15000 | New | Automatic stock dividend reinvestment |

Rows 8 and 9 of `20036875` are identical in every field. They are two real
trades and are stored as two rows. A second run of the same command printed
`fetched 0 PDFs; new filings: 0 parsed, 0 paper, 0 parse_error; 0 new
transactions`.

- Robots: no robots.txt (HTTP 404) on `disclosures-clerk.house.gov`.
- Terms: no click-through. The search page states: "It is unlawful to use the
  information contained in these Financial Disclosure Statements for (A) any
  unlawful purpose, (B) any commercial purpose, other than by news and
  communications media for dissemination to the general public, (C)
  determining or establishing the credit rating of any individual, or (D) use,
  directly or indirectly, in the solicitation of money for any political,
  charitable, or other purpose. See 5 U.S.C. app. § 105(c)(1),(2)." Market 2027
  is a personal, non-commercial simulated contest that places no real orders;
  that is the intended use, and **the owner should confirm it.**
- Cost: free, no key, no account.
- Request rules used by the code: see "Request rules" below.

### Delay (measured)

A second import with `--limit 40` stored the 40 newest PTRs of the window
(filed 2026-10-27 to 2026-11-24): 36 parsed, 3 paper, 1 parse_error. Over the
**36 parsed electronic PTRs**, days from transaction date to `FilingDate`:

| Measure | Min | Median | Max |
|---|---|---|---|
| Newest transaction in the filing | 1 | 21 | 45 |
| Oldest transaction in the filing | 1 | 27.5 | 313 |
| Every transaction (369 rows) | 1 | 40 | 313 |

The large values are late filers: `20035776` (Hageman, 169 rows going back to
2026-01-14) and `20035788` (Cisneros, back to 2026-06-05). 148 of the 369 rows
were filed more than 45 days after the trade: 147 from Hageman's filing and 1
from Cisneros'.

| DocID | Member | Filed | Rows | Traded | Days |
|---|---|---|---|---|---|
| 20036908 | Robert For Onder (MO03) | 2026-11-24 | 12 | 2026-10-29 | 26 |
| 20036875 | Kevin Hern (OK01) | 2026-11-24 | 12 | 2026-10-27 to 2026-11-17 | 7 to 28 |
| 20036848 | Daniel Meuser (PA09) | 2026-11-24 | 1 | 2026-10-27 | 28 |
| 20035776 | Harriet Hageman (WY00) | 2026-11-23 | 169 | 2026-01-14 to 2026-10-20 | 34 to 313 |
| 20036891 | Ed Case (HI01) | 2026-11-21 | 1 | 2026-11-16 | 5 |
| 20036883 | Jennifer McClellan (VA04) | 2026-11-20 | 1 | 2026-11-19 | 1 |
| 20036844 | Thomas H. Kean (NJ07) | 2026-11-19 | 6 | 2026-10-07 to 2026-10-27 | 23 to 43 |
| 20036864 | Terri A. Sewell (AL07) | 2026-11-18 | 1 | 2026-11-05 | 13 |
| 20036855 | Michael Rulli (OH06) | 2026-11-18 | 6 | 2026-10-28 to 2026-11-12 | 6 to 21 |
| 20036849 | Steve Cohen (TN09) | 2026-11-18 | 1 | 2026-10-07 | 42 |
| 20035811 | Byron Donalds (FL19) | 2026-11-16 | 8 | 2026-10-02 | 45 |
| 20035807 | James French Hill (AR02) | 2026-11-13 | 1 | 2026-11-09 | 4 |
| 20035786 | Scott H. Peters (CA50) | 2026-11-13 | 9 | 2026-10-01 to 2026-10-28 | 16 to 43 |
| 20035779 | Suzan K. DelBene (WA01) | 2026-11-13 | 6 | 2026-10-19 to 2026-10-30 | 14 to 25 |
| 20035757 | Jonathan Jackson (IL01) | 2026-11-13 | 4 | 2026-10-01 to 2026-10-22 | 22 to 43 |
| 20035831 | David J. Taylor (OH02) | 2026-11-12 | 19 | 2026-11-03 to 2026-11-05 | 7 to 9 |
| 20035826 | Lloyd Doggett (TX37) | 2026-11-11 | 1 | 2026-10-01 | 41 |
| 20035821 | Richard W. Allen (GA12) | 2026-11-11 | 3 | 2026-10-02 to 2026-10-09 | 33 to 40 |
| 20035806 | Julie Johnson (TX32) | 2026-11-10 | 1 | 2026-10-07 | 34 |
| 20035788 | Gilbert Cisneros (CA31) | 2026-11-10 | 65 | 2026-06-05 to 2026-11-04 | 6 to 158 |
| 20035014 | Thomas Suozzi (NY03) | 2026-11-09 | 2 | 2026-10-13 to 2026-10-15 | 25 to 27 |
| 20024921 | David Kustoff (TN08) | 2026-11-09 | 1 | 2026-10-07 | 33 |
| 20035780 | Nancy Pelosi (CA11) | 2026-11-06 | 1 | 2026-10-07 | 30 |
| 20035775 | John J Mr McGuire (VA05) | 2026-11-06 | 1 | 2026-10-15 | 22 |
| 20035778 | Maria Elvira Salazar (FL27) | 2026-11-05 | 5 | 2026-10-23 | 13 |
| 20035770 | Josh Gottheimer (NJ05) | 2026-11-05 | 3 | 2026-10-12 to 2026-10-26 | 10 to 24 |
| 20035662 | Daniel Meuser (PA09) | 2026-11-05 | 1 | 2026-09-25 | 41 |
| 20035765 | Mike Kelly (PA16) | 2026-11-04 | 2 | 2026-10-01 to 2026-10-15 | 20 to 34 |
| 20035763 | Robert E. Latta (OH05) | 2026-11-03 | 1 | 2026-10-20 | 14 |
| 20035751 | Ann Wagner (MO02) | 2026-11-02 | 1 | 2026-10-20 | 13 |
| 20035743 | Donald Sternoff Beyer (VA08) | 2026-11-01 | 1 | 2026-10-07 | 25 |
| 20035484 | John J Mr McGuire (VA05) | 2026-11-01 | 4 | 2026-09-24 to 2026-10-01 | 31 to 38 |
| 20035591 | Thomas H. Kean (NJ07) | 2026-10-30 | 6 | 2026-09-17 to 2026-09-30 | 30 to 43 |
| 20035727 | David J. Taylor (OH02) | 2026-10-29 | 8 | 2026-10-15 | 14 |
| 20035710 | Kevin Hern (OK01) | 2026-10-28 | 3 | 2026-10-14 to 2026-10-23 | 5 to 14 |
| 20035689 | Suzan K. DelBene (WA01) | 2026-10-28 | 2 | 2026-10-14 | 14 |

Filing to publication: a PDF is online the day it is filed. `20036875` (filed
2026-11-24) has `last-modified: Tue, 24 Nov 2026 18:24:48 GMT`; `20036891`
(filed Saturday 2026-11-21) has `Sat, 21 Nov 2026 18:17:12 GMT`.

Filing to index: the index lags. On Saturday 2026-11-28 both yearly zips had
`last-modified: Fri, 27 Nov 2026 14:00:29 GMT` and the newest `FilingDate` in
the 2026 index was 2026-11-24, so filings of the 25th to the 27th (around the
Thanksgiving holiday) were not listed yet. Both zips were rebuilt at the same
moment, which points to one batch job. One day of checks cannot show its
schedule: expect the index to change at most about once a day and to lag
filings by one to a few days. The importer reads the index, so this lag adds to
the transaction delay.

## Senate eFD (official)

Requested:
- `https://efdsearch.senate.gov/robots.txt`: HTTP 404, **no robots.txt**.
- `https://efdsearch.senate.gov/search/`: HTTP 302 to `/search/home/`, setting
  session and bot-manager cookies (`bm_s`, `bm_so`).
- `https://efdsearch.senate.gov/search/home/`: HTTP 200, `eFD: Home`, a
  `csrftoken` cookie and an `agreement_form`.

The page says "You must agree to the following to be able to search reports."
and quotes "Title 1 of the Ethics in Government Act of 1978, as amended, 5
U.S.C. app. § 105(c)": "It shall be unlawful for any person to obtain or use a
report: for any unlawful purpose; for any commercial purpose, other than by
news and communications media for dissemination to the general public; for
determining or establishing the credit rating of any individual; or for use,
directly or indirectly, in the solicitation of money for any political,
charitable, or other purpose." The checkbox reads "I understand the
prohibitions on obtaining and use of financial disclosure reports."

- The form was **not submitted**: agreeing is a legal choice for the owner
  (spec Assumption 2). Searching also needs the CSRF token and session cookies
  from that page.
- Cost: free.
- Delay: the same STOCK Act deadline as the House (quoted, not measured): a
  report within 30 days of notification and no later than 45 days after the
  transaction.
- Verdict: possible later, only if the owner accepts the agreement. Not
  implemented.

## House and Senate Stock Watcher

Requested:
- `https://house-stock-watcher-data.s3-us-west-2.amazonaws.com/data/all_transactions.json`
- `https://senate-stock-watcher-data.s3-us-west-2.amazonaws.com/aggregate/all_transactions.json`

Both: `HTTP/1.1 403 Forbidden`, `Server: AmazonS3`, body
`<Error><Code>AccessDenied</Code><Message>Access Denied</Message>...`.

- Robots and terms: none apply; the files are not served.
- Cost: was free. Delay: none measurable; the data is gone.
- Verdict: **not usable.**

## Commercial APIs

Checked from public pages only: no sign-up, no key.

- **Finnhub** `https://finnhub.io/docs/api/congressional-trading`: HTTP 200.
  The page's API description lists `/stock/congressional-trading` ("Get stock
  trades data disclosed by members of congress.") with required `symbol`, `from`
  and `to`, and `"premium":"Premium Access Required"`. It is looked up by
  stock, not by member. `https://finnhub.io/robots.txt` disallows only
  `/terms-of-service` and `/faq` for all agents. The pricing page
  (`https://finnhub.io/pricing`, HTTP 200) renders its prices with JavaScript,
  so no price was read.
- **Quiver Quantitative** `https://www.quiverquant.com/pricing/`: HTTP 302 to
  `/register/?next=pricing`; prices are shown only after sign-up.
  `https://www.quiverquant.com/robots.txt` (HTTP 200) disallows `/api/` and
  `/runcongressbacktest` among others. `https://api.quiverquant.com/docs/`:
  HTTP 308 (not followed).
- **Financial Modeling Prep** `https://site.financialmodelingprep.com/robots.txt`,
  `/developer/docs/pricing` and `/developer/docs/stable/house-trading`: all HTTP
  403 from CloudFront, "Request blocked."
- Cost: keyed and paid (Finnhub premium; Quiver behind registration). Delay:
  they republish the official filings, so they can be no faster than them.
- Verdict: out of scope (paid subscriptions, sign-ups and keys).

## Recommendation

Use the **House Clerk PTRs**: official, free, no key, no robots.txt, no
click-through, and the electronic PDFs parse cleanly. This is implemented as
`HouseClerkSource`. Its limits:

- **Paper filings give no transactions.** 58 of 483 PTRs in the 2026 index
  (12.0%), and 11 of the 80 in the 60-day window, are scanned paper. They are
  stored with status `paper` and no rows, never OCR'd. Some active filers file
  only on paper (Diana Harshbarger, 17 PTRs in 2026), so S15 should pick
  members whose filings are `parsed`.
- **House only.** The Senate needs the owner to accept the eFD agreement; no
  Senate code exists. Several House members filed 12 to 19 PTRs in 2026, so
  the House alone gives a real pool. Whether House-only is acceptable for the
  `congress` competitor is the owner's decision.
- **Amendments** are separate filings. A row's `filing_status` (`New`,
  `Amended`) is stored as written, and an amendment that repeats an earlier
  trade is a row of its own. Nothing reconciles them; S15 decides.
- **Missing tickers.** Bonds, funds and private holdings usually have no
  `(TICKER)` (62 of 760 rows in the 58 PDFs checked; 34 of 369 in the delay
  sample). `ticker` is then `None`. A parenthesis that is not ticker-shaped
  (capital letters, digits, `.` or `-`, no spaces) is kept in the asset name.
- **Exact amounts and the spouse category give `parse_error`.** Of the 58
  PDFs checked, 54 parsed, 1 is paper and 3 are `parse_error`: `20035563` and
  `20035734` report a cash amount such as `$344.99` instead of a range, and
  `20035191` uses the form's `Spouse/DC Over $1,000,000` category. Only
  `$X - $Y` and `Over $X` are read, so the whole filing is then `parse_error`
  with no rows and is never re-read.
- **Filer typos stay as filed**, for example a notification date of
  2029-04-29 in `20035776`.
- The 45-day disclosure deadline plus the index lag means trades are usually 2
  to 7 weeks old when first seen; some are months old.

## Request rules

`marketdata/congress/house.py`, the only code that talks to the House site:

- GET only, two URL shapes:
  `https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip`
  and `https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf`.
  `year` must be a 4-digit int and `doc_id` all ASCII digits, or
  `CongressDataError` is raised with no request.
- `User-Agent: Market2027/1.0 (personal research)`, a fixed constant with no
  contact details. No other header is set, and there is no environment
  variable.
- At least 1.0 s between request starts (`MIN_GAP`), a 60 s timeout on every
  request, no retry, and redirects not followed (a 3xx is an error).
- HTTP 429 or 403 raises `Blocked`; the importer then makes no more requests in
  that run. Any other non-2xx status, a network error, a reply over 20 MB, an
  index XML over 50 MB, a bad zip, bad XML (or a root that is not
  `FinancialDisclosure`) or a PDF `pypdf` cannot read raises
  `CongressDataError`. An over-cap reply or index is never parsed.
- Index rows: only `FilingType` `P`. A `P` row whose `DocID` is not all digits,
  whose `FilingDate` is not a real M/D/YYYY date, or with no `Last` name is
  skipped with a warning on the `marketdata.congress.house` logger.

## Import

`import_disclosures(source, store, now, limit=None)` in
`marketdata/congress/importer.py`:

- Reads the index for `now`'s year and the previous year, by the America/New_York
  date. A failed index is an error in the summary and the other index still
  runs; `Blocked` stops the run.
- Fetches the PDF only for filings that are not stored yet and whose
  `filing_date` is within `LOOKBACK_DAYS = 60` days before today (New York),
  newest first. Filings outside the window are not stored.
- A stored filing is never fetched or written again, whatever its status. If
  the index shows a stored filing with a different member name, suffix,
  `state_district` or `filing_date`, the stored row stays, a warning is logged
  and the summary counts a conflict.
- A network or HTTP error on a PDF stores nothing for that filing, so the next
  import tries it again.
- Returns an `ImportSummary`: new filings by status, new transactions,
  conflicts, errors (one short message each), whether it was blocked, and how
  many PDFs it fetched. It never raises for source problems.
- `limit` keeps only the newest `limit` filings of the window, stored or not, so
  it caps the PDFs fetched and a repeat run with the same limit fetches nothing
  new. A limited run never reaches older filings; run without `--limit` for
  the whole window.

Run one live import (writes only to the given file, never trades):

```bash
venv/bin/python scripts/import_congress.py --db /tmp/congress-check/congress.db --limit 5
```

`--db` is required. The file is created if missing; a database that holds other
tables, such as a season database, is refused with one `error:` line and exit
code 2 before any request. The command prints the summary, any errors and the
10 newest stored transactions, and exits 0, or 1 when there were errors or it
was blocked.

The worker has no import job of its own: the `congress` strategy runs one
import at the start of each `pick` and each `mirror` run (and of the catch-up
pick inside a mirror run), into `data/congress.db`. That one store is shared by
every season (the test and the real one); what each season has processed lives
in its own strategy state. See docs/AI-DECISIONS.md "Congress mirror strategy".

## Store

`CongressStore(path)` in `marketdata/congress/store.py` keeps its own SQLite
file, by default `data/congress.db` (created with its folder on the first
write), apart from the season database, like `data/sec_cache.db`. Reading
creates no file, and a file without the tables reads as empty.

- `filings`, key `(source, doc_id)`: `chamber`, `first_name`, `last_name`,
  `suffix` (or NULL), `state_district`, `filing_date` (ISO date), `year`,
  `status` and `first_seen_at` (UTC ISO time of the import that stored it, from
  the injected clock).
- `transactions`, key `(source, doc_id, row_number)`: `row_number` (1-based
  position in the filing), `owner` (`SP`, `JT`, `DC`, or NULL for the member),
  `asset_name`, `ticker` (or NULL), `asset_type` (the two-letter code),
  `transaction_type` (`purchase` for `P`, `sale` for `S`, `partial_sale` for
  `S (partial)`, `exchange` for `E`), `transaction_date` and
  `notification_date` (ISO dates), `amount_low` and `amount_high` (integer
  dollars; `Over $X` is low X+1 and high NULL), `filing_status` and
  `description` (or NULL).
- A filing and its transactions are written in one SQLite transaction.

Statuses:
- `parsed`: the PDF text read cleanly; its rows are stored.
- `paper`: the PDF has no text (a scanned paper filing); no rows.
- `parse_error`: a row had an unknown transaction type, a date that is not a
  real M/D/YYYY date, an amount that is not `$X - $Y` or `Over $X` (an exact
  amount such as `$344.99`, `Spouse/DC Over $1,000,000`, or more than 15
  digits), no asset code or no `Filing Status` line, a row inside a label's
  block, a block after a page break that could be a label's tail or a row, or
  the text has no transaction table. Nothing from that filing is
  stored but the status.

## What S15 can rely on

How the `congress` strategy uses these is in docs/AI-DECISIONS.md "Congress
mirror strategy".


- "Published since the last processed one": `filings.first_seen_at` is when
  this app first saw a filing, never changed afterwards, so acting only on
  filings first seen after the last processed one never backdates (PLAN §3
  rule 4).
- The first run's "previous 45 days": `filing_date` is stored for every filing,
  and the import keeps 60 days, reading the previous year's index too, so on
  2027-01-04 the December 2026 filings are already there.
- Skipping options and cash funds: `asset_type` holds the filing's code (`ST`
  stock, `OP` options, `GS` government securities, `CS` corporate securities,
  `OT` other, and so on) and `ticker` is NULL when the filing gives none.
- A source outage: `import_disclosures` never raises for source problems and
  reports them in the summary; a failed PDF is tried again on the next import.
- Choosing members "from the most active": count `parsed` filings per member;
  `paper` filings show who files on paper.
