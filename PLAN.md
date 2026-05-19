# Static PIT-38/PIT-8C HTML Report Plan

## Summary

Build a local, no-backend static report generator that reads broker CSV files from
`./datasources`, NBP exchange-rate CSV files from `./exchange-rate`, and produces
one self-contained `report.html` covering every tax year that can be calculated
from available exchange-rate data.

The report is for Polish PIT-38 style capital-gains reporting, using 19% tax for
securities income and separate dividend/interest tax reconciliation for foreign
tax already withheld. It is a calculation aid, not legal or tax advice.

Reference rules:

- PIT-38 covers capital gains such as sale of securities and uses a 19% rate:
  https://www.podatki.gov.pl/pit/abc-pit/zeznania/
- Foreign-currency revenue/costs use the NBP average rate from the last working
  day before the revenue/cost date:
  https://www.podatki.gov.pl/pit/twoj-e-pit/pit-38-za-2022/
- Foreign tax paid may be deducted only up to the 19% Polish tax limit:
  https://www.podatki.gov.pl/pit/twoj-e-pit/pit-38-za-2024/
- PIT/ZG is required for foreign income and shows foreign income/revenue and
  tax paid abroad; the attachment is country-based:
  https://www.gov.pl/web/finanse/pitzg

## Data Sources

- IBKR annual Activity Statement CSV files from `./datasources/ibkr`, named
  with the broker's annual statement pattern.
- Tastytrade gain/loss worksheets from `./datasources/tastytrade`.
- Tastytrade email transaction confirmations from
  `./datasources/tastytrade/*Email_Transaction_Confirmation.csv`.
- NBP table A CSV files from `./exchange-rate`.
- Country allocation rules from `datasources/country_allocation.csv`.

Only years with complete available exchange-rate CSV data are reported. With the
current workspace, 2024 and 2025 are calculated; 2026 rows are parsed only as
carry-forward context.

## Calculation Behavior

- Convert each revenue and cost leg independently to PLN using the NBP average
  exchange rate from the last available table date before the transaction date.
- For securities sales, calculate realized gain/loss using FIFO lots across all
  imported broker data unless the broker file already provides reliable matched
  sublot data.
- For Tastytrade gain/loss worksheet rows, use the worksheet's matched open/close
  dates, quantities, cost, proceeds, and gain/loss as the source of truth, then
  convert cost by open date and proceeds by close date.
- For IBKR trades, derive proceeds/costs from quantity, trade price, net cash,
  and commissions, using signed quantity to distinguish buys and sells.
- For positions transferred from Tastytrade to IBKR, use the original Tastytrade
  BUY date for the cost conversion date when email confirmations are available.
  Parse those confirmations as a FIFO transaction stream and apply the remaining
  source-lot dates to the later IBKR sale. Keep IBKR's transferred cost basis as
  the cost amount, allocated across those purchase-date lots.
- Tastytrade email confirmation CSV files use this schema:
  `broker,account_last4,order_id,symbol,side,quantity,price,currency,gross_amount,received_at,filled_at,timezone,source_file`.
  `side` must be `BUY` or `SELL`; `filled_at` supplies the acquisition/disposal
  date; `gross_amount` is used only to allocate IBKR's transferred basis across
  remaining source lots.
- Tastytrade wash-sale adjusted figures are ignored; `NO_WS_COST` /
  `NO_WS_PROCEEDS` columns are used instead, as Polish tax law does not recognise
  the US wash-sale rule.
- Track dividends and interest separately from securities sales.
- For dividends and interest, calculate Polish tax due as
  `max(0, 19% of gross PLN income − foreign withholding tax converted to PLN)`.
- Show withheld tax, gross income, and remaining Polish tax separately for
  dividends and interest.
- Implement the GraniteShares `3STS` reverse split as a corporate action
  effective `2025-06-02`: every 150 old `3STS` units become 1 new unit. Adjust
  open lots before matching later sales; keep total cost basis unchanged.
- Treat post-split `3STE` / ISIN `XS3075487556` as the continuation instrument
  where the data shows that symbol after the 2025-06-02 consolidation. Source:
  https://www.lse.co.uk/rns/3STE/granite-3x-short-tsla-reverse-split-02june25-w4ug3svfbjumlft.html
- Ignore deposits, withdrawals, cash movements, and broker FX translation
  adjustments for capital-gains calculations. Stock transfers are ignored as
  trades, but may be used as metadata when reconciling transferred positions.

## IBKR Withholding Correction Handling

IBKR annual activity statements occasionally contain withholding entries dated in
a prior tax year. These appear when IBKR's paying agent later corrects or
reclassifies a withholding amount (e.g. reclassifying part of an ETF dividend as
return-of-capital, reducing the withheld percentage). The pattern is:

1. A positive reversal entry (same date and description as the original, opposite
   sign) cancels the original amount.
2. A new negative entry (same date, same description) posts the corrected net
   amount.

The Withholding Tax parser does **not** apply a statement-year filter. All
withholding entries, regardless of their event date, are loaded from every annual
file. When both the original entry (from the year-N file) and the
reversal+rebook entries (from the year-N+1 file) are present, they net to the
correct settled amount for the year of the event date.

Concrete pattern: an original withholding entry from one annual file may be
fully reversed and re-posted at a corrected net amount in the following annual
file. The report nets all entries by event date so the corrected settled amount
is used for the tax year.

## PIT/ZG Country Allocation

Country allocation is loaded from `datasources/country_allocation.csv` with
explicit rules by broker, symbol, income type, and listing exchange. Country is
never inferred from ticker text alone.

The PIT/ZG helper output groups by tax year, country, and category:
capital-gains income/revenue, dividend gross income, interest gross income,
and foreign tax paid before applying the Polish 19% deduction limit.

Items that cannot be assigned to a country produce a data-quality warning and are
excluded from PIT/ZG-ready totals until reviewed.

Confirmed allocations are kept in the ignored local
`datasources/country_allocation.csv` file so reviewed country mappings can be
used without committing portfolio-specific details.

## Report Output

The report is a single self-contained `report.html` with no external dependencies.

- Years before `FIRST_VISIBLE_YEAR = 2025` are computed (so prior-year open
  positions feed into the following year's "Otwarte pozycje na początek roku")
  but are not rendered as visible sections. When only one year is visible, the
  year-switcher nav is hidden; the panel carries the `active` class directly so
  it displays without JavaScript.
- Each visible year section includes:
  - PIT-38 summary metrics: proceeds, costs, profit/loss, 19% capital-gains tax.
  - Dividend and interest summary metrics with foreign withholding and top-up due.
  - Data quality warnings for that year.
  - Tabs: Rozliczone transakcje, Transakcje (with Kwota w PLN column),
    Dywidendy, Odsetki, Podatek pobrany za granicą, PIT/ZG kraje, Kursy walut,
    Pominięte operacje, Otwarte pozycje na początek roku, Otwarte pozycje na
    koniec roku.
- Layout is full-width (`max-width: 1920px`). Tab bars wrap onto multiple lines
  instead of scrolling horizontally.
- All monetary columns are right-aligned. Tables are sortable by clicking headers.

## Validation And Tests

Fixture-based tests cover:
- NBP exchange-rate lookup using the previous available table date.
- Cross-year FIFO matching (2024 purchase matched to 2025 sale).
- `3STS` 150:1 reverse split cost-basis preservation.
- Cross-broker sale using IBKR transferred basis fallback.
- Tastytrade email confirmation FIFO parsing using synthetic fixture rows.
- Allocation of transferred basis proportionally across remaining source lots.
- PIT/ZG totals include only confirmed-country allocations; review-required items
  are excluded with a warning.
- PIT/ZG foreign tax uses net withholding after reversals.
- IBKR backdated withholding corrections: 2024-dated entries in the 2025 annual
  file net against the originals so the correct settled amount is used.
- Tastytrade wash-sale adjustment: `NO_WS_COST`/`NO_WS_PROCEEDS` columns are
  preferred over 1099-adjusted figures.

## Assumptions

- The project stays local and offline: no backend, no database, no external API
  calls during normal report generation.
- Python standard library is sufficient; no third-party dependencies.
- The report is a calculation aid for PIT-38/PIT-8C preparation and shows audit
  trails rather than silently producing only final numbers.
- Correct tax treatment of transferred securities requires original acquisition
  dates from the sending broker. Broker transfer dates are not purchase dates and
  should be treated only as temporary fallback metadata.
