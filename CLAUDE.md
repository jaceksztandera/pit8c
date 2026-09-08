# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A local, offline Python tool that reads broker CSV exports plus NBP exchange-rate
tables and generates a single self-contained `report.html` to support Polish
PIT-38/PIT-8C tax preparation (capital gains, dividends, interest). It is a
calculation aid, not tax advice — computed figures depend on manually reviewed
warnings and country allocations.

The entire implementation is one file: `pit8c_report.py` (~1600 lines). Tests
are in `test_pit8c_report.py`. There is no build step, package manager, or
third-party dependency — Python 3.10+ standard library only.

This repo intentionally keeps exactly two markdown files, this one and
`README.md` — don't add a `PLAN.md`/design-notes/etc. file; fold new
rationale into these two instead (rules/architecture → here, usage/output → README).

## Commands

```bash
# Generate the report (reads ./datasources and ./exchange-rate, writes ./report.html)
python3 pit8c_report.py

# Custom paths
python3 pit8c_report.py --root /path/to/project --output /path/to/report.html

# Run all tests
python3 -m unittest

# Run a single test
python3 -m unittest test_pit8c_report.Pit8cReportTests.test_fifo_matches_cross_year_purchase_to_next_year_sale

# Verify a new test catches its target bug: check out the pre-fix file, copy
# the test + exchange-rate/ fixtures alongside it, and confirm it fails there
git show HEAD^:pit8c_report.py > /tmp/scratch/pit8c_report.py
```

Tests load real fixture data from `./exchange-rate` (checked into git) but do
not depend on `./datasources` (private, gitignored) — synthetic `Trade`/`CashEvent`
fixtures are constructed inline instead.
Never pass a real path (e.g. `Path(".")`) into `load_country_allocations` or
similar loaders from a test — it silently reads your private
`datasources/country_allocation.csv` and the result depends on what's in it.
Build a synthetic allocations dict, or point at a `tempfile.TemporaryDirectory()`.

## Architecture

`pit8c_report.py` is a straight-line pipeline: parse → convert → match → allocate → render.
Reading it top-to-bottom follows the pipeline order.

1. **Exchange rates** (`ExchangeRates`) — loads NBP table-A CSVs from
   `exchange-rate/*.csv` (cp1250, `;`-delimited, columns like `1USD`). `convert()`
   always uses the last available rate *before* the requested date (never same-day),
   per PIT-38 rules.

2. **Parsing** — two independent broker parsers feed a common `Trade`/`CashEvent`
   model:
   - `parse_ibkr_activity_files` walks IBKR's annual Activity Statement CSV
     section-by-section (`Trades`, `Dividends`, `Interest`, `Withholding Tax`,
     `Open Positions`, `Transfers`, `Deposits & Withdrawals`, `Corporate Actions`),
     keyed off the `Header`/`Data` row markers IBKR uses instead of a fixed schema.
   - `parse_tastytrade` reads Tastytrade's gain/loss worksheet, trusting its
     pre-matched open/close dates and quantities as source of truth rather than
     re-running FIFO. `NO_WS_COST`/`NO_WS_PROCEEDS` are preferred over 1099
     wash-sale-adjusted columns (Polish law doesn't recognize US wash-sale rules).
   - `parse_tastytrade_email_confirmation_lots` reconstructs a FIFO purchase
     stream from Tastytrade email confirmations, used only to recover original
     acquisition dates/lots for positions later transferred to and sold via IBKR
     (see "Transferred-position basis" below).

3. **FIFO matching** (`calculate_fifo`) — matches IBKR sells against open lots in
   trade-date order. Falls back, per symbol/close-date, to `BasisFallback` entries
   (IBKR's reported transferred cost basis) when no local lot exists — this is how
   ACATS-transferred positions get a cost basis without an IBKR purchase record.
   Also applies the one hardcoded corporate action: the GraniteShares `3STS→3STE`
   150:1 reverse split effective `SPLIT_EFFECTIVE_DATE` (2025-06-02), converting
   remaining open `3STS` lots in place before any post-split `3STE` sale can match.

4. **Transferred-position basis** — when a position moves from Tastytrade to IBKR
   via ACATS, IBKR knows the transferred cost total but not the original per-lot
   purchase dates. `apply_email_confirmation_dates_to_fallbacks` reallocates each
   `BasisFallback` across the Tastytrade email-confirmation FIFO lots so the
   original acquisition date (not the transfer date) is used for exchange-rate
   conversion. Without a matching email confirmation, the transfer date is used as
   a fallback and a warning is emitted.

5. **Withholding tax reconciliation** — the Withholding Tax section is parsed
   from *every* annual file without a statement-year filter, by design: IBKR
   sometimes reverses and reposts a prior-year withholding entry in a later
   annual file (rate correction / return-of-capital reclassification). The
   pattern is a positive reversal entry (same date/description as the
   original, opposite sign) followed by a new negative entry posting the
   corrected net amount, both dated with the *original* event date but
   appearing in the next year's annual file. Netting by event date across
   files, rather than filtering by file year, is what makes the corrected
   amount land in the right tax year.

6. **PIT/ZG country allocation** (`load_country_allocations`, `build_pitzg_totals`) —
   country is never inferred from ticker symbol. Allocation is an explicit lookup
   table at `datasources/country_allocation.csv` (falls back to
   `country_allocation_draft.csv`, with a warning, if the reviewed file is absent).
   Rows are keyed by `(broker, symbol, income_type)` with a `(broker, "", income_type)`
   wildcard fallback. Rows marked `review_required` are excluded from PIT/ZG-ready
   totals and surface as warnings instead — never silently included.

7. **Rendering** (`render_report`) — pure string templating (f-strings + a small
   `table()`/`badge()`/`h()` helper set), no template engine. Years before
   `FIRST_VISIBLE_YEAR` (2025) are still computed — their realized lots and
   year-end open positions feed forward — but are not rendered as visible
   sections, so don't assume `data.years` == rendered years. Sorting and tab
   switching are client-side vanilla JS embedded directly in the HTML string.

### Key invariants to preserve when changing calculation logic

- Revenue and cost legs of a transaction are converted to PLN **independently**,
  each using the NBP rate for its own date — never convert a net gain/loss figure
  as a single amount.
- FIFO lot matching operates on `canonical_symbol()`-normalized symbols so
  pre/post-split symbols and IBKR's mangled long-form 3STS identifiers match
  correctly.
- Every dict keyed by symbol (`fallback_key()`, FIFO lot lookup, allocation
  lookup) must canonicalize consistently on both the write and read side — a
  raw-vs-canonical mismatch silently drops matches instead of raising, with no
  warning (this bit `fallback_key()` for the mangled 3STS ID before it was fixed).
- Money values are `Decimal`, quantized with `q2()` (`ROUND_HALF_UP` to 0.01)
  only at formatting time, not in intermediate calculations.
- Deposits, withdrawals, cash transfers, stock transfers, and broker FX
  translation adjustments are never treated as taxable trades — transfers are
  only used as fallback metadata for basis reconciliation.
- Any code path that drops a trade or cash event for missing/unmatched data
  must append a `warnings` entry — a bare `continue`/`except: pass` before
  conversion makes the item vanish from every total with no audit trail.
- `build_pitzg_totals` returns `[]` immediately when `allocations` is entirely
  empty (no allocation file loaded at all) — a different branch than "no
  allocation for this one symbol". Testing the per-symbol warning needs a
  non-empty allocations dict with at least one unrelated entry.
- Dividend/interest Polish tax due is `max(0, 19% of gross PLN income −
  foreign withholding tax converted to PLN)` (`TAX_RATE` in `pit8c_report.py`)
  — this `max(0, …)` is what caps the foreign tax credit at the Polish rate;
  don't add a separate credit-cap calculation.

## Tax-rule references

Consult these before changing tax-calculation behavior — they're the source of
the rates/dates encoded in `pit8c_report.py`:

- PIT-38 capital-gains 19% rate: https://www.podatki.gov.pl/pit/abc-pit/zeznania/
- NBP rate-before-transaction-date rule: https://www.podatki.gov.pl/pit/twoj-e-pit/pit-38-za-2022/
- Foreign tax credit capped at the 19% Polish tax due: https://www.podatki.gov.pl/pit/twoj-e-pit/pit-38-za-2024/
- PIT/ZG foreign-income/country attachment: https://www.gov.pl/web/finanse/pitzg
- GraniteShares `3STS`→`3STE` 150:1 reverse split (ISIN `XS3075487556`,
  effective 2025-06-02): https://www.lse.co.uk/rns/3STE/granite-3x-short-tsla-reverse-split-02june25-w4ug3svfbjumlft.html

## Data layout

- `datasources/` — private broker exports and the country allocation CSV, gitignored.
  Expected filenames: `datasources/ibkr/U<account>_<year>_<year>.csv`,
  `datasources/tastytrade/<year>-<account>-gain_loss_tax_worksheet.csv`,
  `datasources/tastytrade/*Email_Transaction_Confirmation.csv`.
- `exchange-rate/` — NBP table-A archive CSVs, checked into git, used by both the
  generator and the tests.
- `report.html` — generated output, gitignored.
  Its `@media print` block already produces a tax-office-ready PDF via browser
  Print → Save as PDF (expands all tabs/years, drops nav) — don't add a PDF
  library for this; it's intentionally out of scope for the dependency-free design.
