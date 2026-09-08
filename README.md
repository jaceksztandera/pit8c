# Personal PIT-38/PIT-8C Report Helper

Local Python tool for generating a self-contained HTML helper report from broker
CSV exports and NBP exchange-rate tables. The report is intended to support
Polish PIT-38/PIT-8C preparation for securities transactions, dividends, and
interest.

This project is a calculation aid, not legal or tax advice. Review the generated
warnings, source rows, exchange rates, and PIT/ZG country allocations before
using the numbers in a tax return.

The rates and rules it applies come from:

- PIT-38 capital-gains 19% rate: https://www.podatki.gov.pl/pit/abc-pit/zeznania/
- NBP rate-before-transaction-date rule: https://www.podatki.gov.pl/pit/twoj-e-pit/pit-38-za-2022/
- Foreign tax credit capped at the 19% Polish tax due: https://www.podatki.gov.pl/pit/twoj-e-pit/pit-38-za-2024/
- PIT/ZG foreign-income/country attachment: https://www.gov.pl/web/finanse/pitzg

## What It Does

- Reads IBKR annual Activity Statement CSV files.
- Reads Tastytrade gain/loss worksheet CSV files.
- Reads Tastytrade email transaction confirmation CSV files to recover original
  acquisition dates for positions later sold through IBKR.
- Reads NBP table A exchange-rate CSV files from `exchange-rate/`.
- Converts revenue and cost legs separately using the NBP average rate from the
  last available table date before the transaction date.
- Calculates realized securities gains/losses with FIFO matching.
- Tracks dividends, interest, and foreign withholding tax separately.
- Calculates estimated 19% Polish tax on capital gains and top-up tax due for
  dividends/interest after foreign withholding.
- Builds PIT/ZG-ready country totals only from reviewed allocation rules.
- Generates one static `report.html` with embedded CSS and JavaScript. No server,
  database, or external runtime service is required.

## Requirements

- Python 3.10 or newer.
- No third-party Python packages are required for normal use or tests.

## Input Files

Place private broker exports under `datasources/`. That directory is ignored by
Git so portfolio data is not committed accidentally.

Expected layout:

```text
datasources/
  ibkr/
    U<account>_2024_2024.csv
    U<account>_2025_2025.csv
  tastytrade/
    <year>-<account>-gain_loss_tax_worksheet.csv
    *Email_Transaction_Confirmation.csv
  country_allocation.csv
exchange-rate/
  archiwum_tab_a_2024.csv
  archiwum_tab_a_2025.csv
```

NBP exchange-rate CSV files should be table A archive files with semicolon
separators and columns such as `1USD`, `1EUR`, and `1GBP`.

Tastytrade email confirmation files use this schema:

```csv
broker,account_last4,order_id,symbol,side,quantity,price,currency,gross_amount,received_at,filled_at,timezone,source_file
```

`side` should be `BUY` or `SELL`. `filled_at` is used as the acquisition or
disposal date. `gross_amount` is used only to allocate IBKR transferred basis
across remaining source lots.

## PIT/ZG Country Allocation

Country allocation is loaded from `datasources/country_allocation.csv`. If that
file is missing, the generator falls back to
`datasources/country_allocation_draft.csv` when present.

The allocation file is intentionally explicit. Country is not inferred from a
ticker alone. Rows marked as requiring review are excluded from PIT/ZG-ready
totals and reported as warnings.

Important columns:

- `broker`
- `symbol`
- `income_type`
- `listing_exchange`
- `recommended_pitzg_country`
- `recommended_country_name`
- `review_required`

Common `income_type` values are `capital_gain`, `dividend`,
`dividend_withholding`, `credit_interest`, `credit_interest_withholding`,
`syep_interest`, and `syep_interest_withholding`.

## Generate The Report

From the repository root:

```bash
python3 pit8c_report.py
```

The default command reads from the current directory and writes `report.html`.

Optional paths:

```bash
python3 pit8c_report.py --root /path/to/project --output /path/to/report.html
```

Open the generated HTML file directly in a browser. It is self-contained and has
no external assets or network dependencies.

## Report Contents

Each visible tax year includes:

- PIT-38 summary metrics: proceeds, costs, profit/loss, and estimated 19%
  capital-gains tax.
- Dividend and interest summary metrics with foreign withholding and Polish
  top-up tax due.
- Data-quality warnings.
- Tables for realized transactions, raw transactions, dividends, interest,
  foreign withholding, PIT/ZG country totals, exchange rates, ignored operations,
  and open positions (start- and end-of-year).

Years before `FIRST_VISIBLE_YEAR` in `pit8c_report.py` are still computed so
prior-year positions can feed later years, but they are not rendered as visible
sections. If only one year is visible, the year-switcher nav is hidden. All
monetary columns are right-aligned and every table is sortable by clicking its
header. The layout is full-width; the `@media print` styling produces a
tax-office-ready PDF via the browser's Print → Save as PDF.

## Tests

Run the test suite with:

```bash
python3 -m unittest
```

The tests cover exchange-rate lookup, FIFO matching, the 3STS/3STE reverse
split, transferred-basis fallback handling, Tastytrade confirmation parsing,
PIT/ZG allocation behavior, withholding reversals, and Tastytrade wash-sale
column preference.

## Calculation Notes

- Securities income uses a 19% capital-gains rate.
- Foreign-currency revenue and cost are converted independently.
- Tastytrade `NO_WS_COST` and `NO_WS_PROCEEDS` are preferred over wash-sale
  adjusted 1099 columns.
- IBKR withholding rows are not filtered by statement year, so backdated
  reversal/rebook corrections can net against the original event date.
- The GraniteShares `3STS` reverse split is handled as a 150:1 consolidation
  effective 2025-06-02, with `3STE` treated as the continuation symbol.
- Deposits, withdrawals, cash movements, stock transfers, and broker FX
  translation adjustments are ignored as taxable trades, although transfers may
  be used as metadata for transferred-basis handling.

## Repository Layout

```text
pit8c_report.py        Report parser, calculator, and HTML renderer
test_pit8c_report.py   Unit tests
exchange-rate/         NBP exchange-rate CSV files
datasources/           Private broker exports and allocation files (ignored)
report.html            Generated report output (ignored)
```

## Known Limitations

- The tool currently requires at least one IBKR annual Activity Statement file,
  even if Tastytrade files are also present.
- Broker CSV formats are parsed by the fields used in the current fixtures. New
  broker export formats may require parser updates.
- Missing exchange-rate data or unreviewed country mappings can materially
  change the results. Treat warnings as required review items.
