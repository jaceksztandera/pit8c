#!/usr/bin/env python3
"""Generate a local PIT-38/PIT-8C helper report from broker CSV exports."""

from __future__ import annotations

import argparse
import bisect
import csv
import html
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Iterable


TAX_RATE = Decimal("0.19")
PLN = "PLN"
SPLIT_EFFECTIVE_DATE = date(2025, 6, 2)
MONEY = Decimal("0.01")


def d(value: object) -> Decimal:
    text = str(value or "").strip()
    if text in {"", "-", "--"}:
        return Decimal("0")
    text = text.replace("$", "").replace(",", "")
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Cannot parse decimal value {value!r}") from exc


def q2(value: Decimal) -> Decimal:
    return value.quantize(MONEY, rounding=ROUND_HALF_UP)


def parse_date(value: str) -> date:
    text = value.strip().strip('"')
    if ";" in text:
        text = text.split(";", 1)[0]
    if "," in text:
        text = text.split(",", 1)[0]
    text = text.strip()
    if re.fullmatch(r"\d{8}", text):
        return datetime.strptime(text, "%Y%m%d").date()
    return datetime.strptime(text[:10], "%Y-%m-%d").date()


def signed_side(quantity: Decimal) -> str:
    return "buy" if quantity > 0 else "sell"


@dataclass(frozen=True)
class RateUse:
    requested_date: date
    rate_date: date
    currency: str
    rate: Decimal


class ExchangeRates:
    def __init__(self) -> None:
        self._rates: dict[str, dict[date, Decimal]] = defaultdict(dict)
        self._dates: list[date] = []

    @classmethod
    def load(cls, directory: Path) -> "ExchangeRates":
        rates = cls()
        for path in sorted(directory.glob("*.csv")):
            with path.open("r", encoding="cp1250", newline="") as handle:
                reader = csv.reader(handle, delimiter=";")
                headers = next(reader, [])
                columns: list[tuple[int, str, Decimal]] = []
                for index, header in enumerate(headers):
                    match = re.fullmatch(r"(\d+)([A-Z]{3})", header.strip())
                    if match:
                        columns.append((index, match.group(2), Decimal(match.group(1))))
                for row in reader:
                    if not row or not row[0].strip():
                        continue
                    if not re.fullmatch(r"\d{8}|\d{4}-\d{2}-\d{2}", row[0].strip()):
                        continue
                    rate_date = parse_date(row[0])
                    for index, currency, multiplier in columns:
                        if index >= len(row) or not row[index].strip():
                            continue
                        raw = row[index].strip().replace(",", ".")
                        rates._rates[currency][rate_date] = Decimal(raw) / multiplier
        all_dates = set()
        for currency_rates in rates._rates.values():
            all_dates.update(currency_rates)
        rates._dates = sorted(all_dates)
        return rates

    @property
    def years(self) -> set[int]:
        return {item.year for item in self._dates}

    def convert(self, amount: Decimal, currency: str, at: date) -> tuple[Decimal, RateUse | None]:
        currency = currency.upper()
        if currency == PLN:
            return amount, RateUse(at, at, PLN, Decimal("1"))
        if currency not in self._rates:
            raise KeyError(f"Missing exchange-rate column for {currency}")
        dates = sorted(self._rates[currency])
        index = bisect.bisect_left(dates, at) - 1
        if index < 0:
            raise KeyError(f"No {currency} exchange rate before {at.isoformat()}")
        rate_date = dates[index]
        rate = self._rates[currency][rate_date]
        return amount * rate, RateUse(at, rate_date, currency, rate)


@dataclass
class Trade:
    broker: str
    source: str
    source_id: str
    trade_date: date
    symbol: str
    quantity: Decimal
    currency: str
    price: Decimal
    net_amount: Decimal
    description: str = ""
    source_order: int = 0
    net_amount_pln: Decimal = Decimal("0")

    @property
    def side(self) -> str:
        return signed_side(self.quantity)


@dataclass
class CashEvent:
    broker: str
    source: str
    source_id: str
    event_date: date
    kind: str
    symbol: str
    currency: str
    amount: Decimal
    description: str
    base_pln: Decimal = Decimal("0")
    rate_use: RateUse | None = None


@dataclass
class RealizedLot:
    broker: str
    source: str
    year: int
    symbol: str
    quantity: Decimal
    open_date: date
    close_date: date
    cost_pln: Decimal
    proceeds_pln: Decimal
    gain_pln: Decimal
    cost_original: Decimal
    proceeds_original: Decimal
    cost_currency: str
    proceeds_currency: str
    note: str = ""


@dataclass
class OpenLot:
    broker: str
    symbol: str
    quantity: Decimal
    open_date: date
    cost_pln: Decimal
    cost_original: Decimal
    currency: str
    source: str


@dataclass
class BasisFallback:
    broker: str
    source: str
    close_date: date
    symbol: str
    quantity: Decimal
    currency: str
    basis_original: Decimal
    cost_date: date | None = None
    cost_date_source: str = ""


@dataclass(frozen=True)
class CountryAllocation:
    scope: str
    broker: str
    symbol: str
    income_type: str
    listing_exchange: str
    country: str
    country_name: str
    confidence: str
    review_required: bool


@dataclass
class PitzgTotal:
    year: int
    country: str
    country_name: str
    capital_gain_revenue_pln: Decimal = Decimal("0")
    capital_gain_income_pln: Decimal = Decimal("0")
    dividend_gross_pln: Decimal = Decimal("0")
    interest_gross_pln: Decimal = Decimal("0")
    foreign_tax_paid_pln: Decimal = Decimal("0")


@dataclass
class ReportData:
    years: list[int]
    trades: list[Trade]
    ignored: list[dict[str, str]]
    cash_events: list[CashEvent]
    realized: list[RealizedLot]
    open_lots: list[OpenLot]
    rate_uses: list[RateUse]
    warnings: list[str]
    year_end_open_lots: dict[int, list[OpenLot]] = field(default_factory=dict)
    pitzg_totals: list[PitzgTotal] = field(default_factory=list)
    country_allocations: dict[tuple[str, str, str], CountryAllocation] = field(default_factory=dict)


def read_csv_rows(path: Path) -> Iterable[list[str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.reader(handle):
            yield row


def is_annual_activity_file(path: Path) -> bool:
    return bool(re.fullmatch(r"U\d+_\d{4}_\d{4}\.csv", path.name))


def annual_activity_files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.glob("U*_*.csv") if is_annual_activity_file(path))


def annual_activity_year(path: Path) -> int | None:
    match = re.fullmatch(r"U\d+_(\d{4})_(\d{4})\.csv", path.name)
    if not match or match.group(1) != match.group(2):
        return None
    return int(match.group(1))


def matching_transfer_date(transfers: dict[str, list[tuple[date, Decimal]]], symbol: str, quantity: Decimal, close_date: date) -> date | None:
    candidates = [item_date for item_date, item_quantity in transfers.get(canonical_symbol(symbol), []) if item_date <= close_date and item_quantity >= quantity]
    return max(candidates) if candidates else None


def parse_email_confirmation_datetime(value: str) -> date:
    text = value.strip().strip('"')
    return datetime.strptime(text[:10], "%Y-%m-%d").date()


def parse_tastytrade_email_confirmation_lots(directory: Path) -> dict[str, list[OpenLot]]:
    lots: dict[str, deque[OpenLot]] = defaultdict(deque)
    for path in sorted(directory.glob("*Email_Transaction_Confirmation.csv")):
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                symbol = canonical_symbol(row["symbol"])
                quantity = d(row["quantity"])
                gross_amount = d(row["gross_amount"])
                currency = row["currency"].upper()
                fill_date = parse_email_confirmation_datetime(row["filled_at"])
                source = row.get("source_file") or path.name
                if row["side"].upper() == "BUY":
                    lots[symbol].append(
                        OpenLot(
                            broker="Tastytrade",
                            symbol=symbol,
                            quantity=quantity,
                            open_date=fill_date,
                            cost_pln=Decimal("0"),
                            cost_original=gross_amount,
                            currency=currency,
                            source=source,
                        )
                    )
                    continue

                remaining = quantity
                while remaining > 0 and lots[symbol]:
                    lot = lots[symbol][0]
                    matched = min(remaining, lot.quantity)
                    if matched == lot.quantity:
                        lots[symbol].popleft()
                    else:
                        ratio = matched / lot.quantity
                        lot.quantity -= matched
                        lot.cost_original -= lot.cost_original * ratio
                    remaining -= matched
    return {symbol: list(symbol_lots) for symbol, symbol_lots in lots.items()}


def apply_email_confirmation_dates_to_fallbacks(
    fallbacks: list[BasisFallback],
    confirmation_lots: dict[str, list[OpenLot]],
) -> list[BasisFallback]:
    enriched: list[BasisFallback] = []
    remaining_lots = {symbol: deque(lots) for symbol, lots in confirmation_lots.items()}
    for fallback in fallbacks:
        symbol = canonical_symbol(fallback.symbol)
        source_lots = remaining_lots.get(symbol)
        if not source_lots:
            enriched.append(fallback)
            continue

        needed = fallback.quantity
        matched_lots: list[OpenLot] = []
        while needed > 0 and source_lots:
            lot = source_lots[0]
            matched = min(needed, lot.quantity)
            matched_cost = lot.cost_original * (matched / lot.quantity)
            matched_lots.append(
                OpenLot(
                    broker=lot.broker,
                    symbol=lot.symbol,
                    quantity=matched,
                    open_date=lot.open_date,
                    cost_pln=Decimal("0"),
                    cost_original=matched_cost,
                    currency=lot.currency,
                    source=lot.source,
                )
            )
            if matched == lot.quantity:
                source_lots.popleft()
            else:
                lot.quantity -= matched
                lot.cost_original -= matched_cost
            needed -= matched

        if needed > Decimal("0.00000001") or not matched_lots:
            enriched.append(fallback)
            continue

        matched_total_cost = sum((lot.cost_original for lot in matched_lots), Decimal("0"))
        allocated_so_far = Decimal("0")
        for index, lot in enumerate(matched_lots):
            if index == len(matched_lots) - 1:
                allocated_basis = fallback.basis_original - allocated_so_far
            else:
                allocated_basis = fallback.basis_original * (lot.cost_original / matched_total_cost)
                allocated_so_far += allocated_basis
            enriched.append(
                BasisFallback(
                    broker=fallback.broker,
                    source=lot.source,
                    close_date=fallback.close_date,
                    symbol=fallback.symbol,
                    quantity=lot.quantity,
                    currency=fallback.currency,
                    basis_original=allocated_basis,
                    cost_date=lot.open_date,
                    cost_date_source=lot.source,
                )
            )
    return enriched


def parse_ibkr_activity_files(directory: Path) -> tuple[list[Trade], list[CashEvent], list[dict[str, str]], list[BasisFallback], dict[int, list[OpenLot]]]:
    trades: list[Trade] = []
    cash_events: list[CashEvent] = []
    ignored: list[dict[str, str]] = []
    basis_fallbacks: list[BasisFallback] = []
    year_end_open_lots: dict[int, list[OpenLot]] = defaultdict(list)
    transfers: dict[str, list[tuple[date, Decimal]]] = defaultdict(list)
    source_order = 0
    for path in annual_activity_files(directory):
        statement_year = annual_activity_year(path)
        current_section = ""
        current_header: list[str] = []
        for row in read_csv_rows(path):
            if not row:
                continue
            if row[1:2] == ["Header"]:
                current_section = row[0]
                current_header = row
                continue
            if len(row) < 3 or row[1] != "Data":
                continue
            if current_section == "Trades":
                if len(row) < 14 or row[2] != "Order" or row[3] != "Stocks":
                    continue
                trade_date = parse_date(row[6])
                if statement_year and trade_date.year != statement_year:
                    continue
                quantity = d(row[7])
                if quantity == 0:
                    continue
                source_order += 1
                currency = row[4].upper()
                symbol = row[5]
                commission = d(row[11])
                net_amount = d(row[10]) + commission
                trades.append(
                    Trade(
                        broker="IBKR",
                        source=str(path),
                        source_id=f"{path.name}:{source_order}",
                        trade_date=trade_date,
                        symbol=symbol,
                        quantity=quantity,
                        currency=currency,
                        price=d(row[8]),
                        net_amount=net_amount,
                        description=symbol,
                        source_order=source_order,
                    )
                )
                code = row[15] if len(row) > 15 else row[-1]
                basis = d(row[12]) if len(row) > 12 else Decimal("0")
                if quantity < 0 and "C" in code and basis != 0:
                    fallback_quantity = abs(quantity)
                    basis_fallbacks.append(
                        BasisFallback(
                            broker="IBKR",
                            source=str(path),
                            close_date=trade_date,
                            symbol=symbol,
                            quantity=fallback_quantity,
                            currency=currency,
                            basis_original=abs(basis),
                            cost_date=matching_transfer_date(transfers, symbol, fallback_quantity, trade_date),
                            cost_date_source="data transferu ACATS",
                        )
                    )
            elif current_section in {"Dividends", "Interest"}:
                if len(row) < 6 or row[2] == "Total":
                    continue
                if not row[3].strip():
                    continue
                event_date = parse_date(row[3])
                if statement_year and event_date.year != statement_year:
                    continue
                cash_events.append(
                    CashEvent(
                        broker="IBKR",
                        source=str(path),
                        source_id=f"{path.name}:{current_section}:{event_date}:{row[5]}",
                        event_date=event_date,
                        kind="dividend" if current_section == "Dividends" else "interest",
                        symbol=row[4].split("(", 1)[0] if current_section == "Dividends" else "",
                        currency=row[2].upper(),
                        amount=d(row[5]),
                        description=row[4],
                    )
                )
            elif current_section == "Withholding Tax":
                if len(row) < 7 or row[2] == "Total":
                    continue
                if not row[3].strip():
                    continue
                event_date = parse_date(row[3])
                description = row[4]
                symbol = "" if withholding_bucket(CashEvent("", "", "", event_date, "withholding", "", row[2].upper(), d(row[5]), description)) == "interest" else description.split("(", 1)[0]
                cash_events.append(
                    CashEvent(
                        broker="IBKR",
                        source=str(path),
                        source_id=f"{path.name}:withholding:{event_date}:{row[4]}:{row[5]}",
                        event_date=event_date,
                        kind="withholding",
                        symbol=symbol,
                        currency=row[2].upper(),
                        amount=d(row[5]),
                        description=description,
                    )
                )
            elif current_section == "Open Positions":
                if not statement_year or len(row) != len(current_header):
                    continue
                record = dict(zip(current_header, row))
                if record.get("DataDiscriminator") != "Summary" or record.get("Asset Category") != "Stocks":
                    continue
                quantity = d(record.get("Quantity"))
                cost_basis = d(record.get("Cost Basis"))
                if quantity <= 0 or cost_basis == 0:
                    continue
                year_end_open_lots[statement_year].append(
                    OpenLot(
                        broker="IBKR",
                        symbol=canonical_symbol(record.get("Symbol", "")),
                        quantity=quantity,
                        open_date=date(statement_year, 12, 31),
                        cost_pln=Decimal("0"),
                        cost_original=cost_basis,
                        currency=(record.get("Currency") or "").upper(),
                        source=str(path),
                    )
                )
            elif current_section == "Transfers":
                if len(row) == len(current_header):
                    record = dict(zip(current_header, row))
                    if record.get("Asset Category") == "Stocks" and record.get("Direction") == "In":
                        quantity = d(record.get("Qty"))
                        if quantity > 0:
                            transfers[canonical_symbol(record.get("Symbol", ""))].append((parse_date(record.get("Date", "")), quantity))
                ignored.append({"source": str(path), "date": row[5] if len(row) > 5 else "", "type": current_section, "description": row[4] if len(row) > 4 else ""})
            elif current_section in {"Deposits & Withdrawals", "Corporate Actions"}:
                ignored.append({"source": str(path), "date": row[3] if len(row) > 3 else "", "type": current_section, "description": row[4] if len(row) > 4 else ""})
    return trades, cash_events, ignored, basis_fallbacks, dict(year_end_open_lots)


def parse_tastytrade(directory: Path, rates: ExchangeRates, warnings: list[str]) -> tuple[list[RealizedLot], list[RateUse]]:
    realized: list[RealizedLot] = []
    rate_uses: list[RateUse] = []
    for path in sorted(directory.glob("*gain_loss_tax_worksheet.csv")):
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                close_date = parse_date(row["CLOSE_DATE"])
                open_date = parse_date(row["OPEN_DATE"])
                quantity = d(row["QUANTITY"])
                cost_original = abs(d(row.get("NO_WS_COST") or row.get("1099_COST")))
                proceeds_original = abs(d(row.get("NO_WS_PROCEEDS") or row.get("1099_PROCEEDS")))
                try:
                    cost_pln, cost_rate = rates.convert(cost_original, "USD", open_date)
                    proceeds_pln, proceeds_rate = rates.convert(proceeds_original, "USD", close_date)
                    rate_uses.extend([item for item in [cost_rate, proceeds_rate] if item])
                except KeyError as exc:
                    warnings.append(f"{path}: skipped Tastytrade row {row.get('SUBLOT_ID')} because {exc}")
                    continue
                realized.append(
                    RealizedLot(
                        broker="Tastytrade",
                        source=str(path),
                        year=close_date.year,
                        symbol=row["SYMBOL"],
                        quantity=quantity,
                        open_date=open_date,
                        close_date=close_date,
                        cost_pln=cost_pln,
                        proceeds_pln=proceeds_pln,
                        gain_pln=proceeds_pln - cost_pln,
                        cost_original=cost_original,
                        proceeds_original=proceeds_original,
                        cost_currency="USD",
                        proceeds_currency="USD",
                        note=row.get("DISPOSAL_METHOD", ""),
                    )
                )
    return realized, rate_uses


def convert_year_end_open_lots(
    year_end_open_lots: dict[int, list[OpenLot]],
    rates: ExchangeRates,
    warnings: list[str],
) -> dict[int, list[OpenLot]]:
    converted: dict[int, list[OpenLot]] = {}
    for year, lots in sorted(year_end_open_lots.items()):
        converted[year] = []
        valuation_date = date(year + 1, 1, 1)
        for lot in lots:
            try:
                cost_pln, _ = rates.convert(lot.cost_original, lot.currency, valuation_date)
            except KeyError as exc:
                warnings.append(f"Nie można przeliczyć pozycji otwartej {lot.symbol} na koniec {year}: {exc}")
                cost_pln = Decimal("0")
            converted[year].append(
                OpenLot(
                    broker=lot.broker,
                    symbol=lot.symbol,
                    quantity=lot.quantity,
                    open_date=lot.open_date,
                    cost_pln=cost_pln,
                    cost_original=lot.cost_original,
                    currency=lot.currency,
                    source=lot.source,
                )
            )
    return converted


def dedupe_trades(trades: Iterable[Trade]) -> list[Trade]:
    result: list[Trade] = []
    seen_ids: set[tuple[str, str, str]] = set()
    seen_fallback: set[tuple[str, date, str, Decimal, Decimal, Decimal, str]] = set()
    seen_execution: set[tuple[str, date, str, Decimal, Decimal, str]] = set()
    for trade in sorted(trades, key=lambda item: (item.trade_date, item.source_order, item.broker, item.symbol, item.quantity, item.net_amount)):
        if trade.source_id:
            key = (trade.broker, trade.source_id, trade.symbol)
            if key in seen_ids:
                continue
            seen_ids.add(key)
        execution = (trade.broker, trade.trade_date, trade.symbol, trade.quantity, trade.price, trade.currency)
        if execution in seen_execution:
            continue
        seen_execution.add(execution)
        fallback = (trade.broker, trade.trade_date, trade.symbol, trade.quantity, trade.price, trade.net_amount, trade.currency)
        if fallback in seen_fallback:
            continue
        seen_fallback.add(fallback)
        result.append(trade)
    return result


def withholding_bucket(event: CashEvent) -> str:
    text = event.description.upper()
    if "CREDIT INT" in text or "INTEREST" in text:
        return "interest"
    return "dividend"


def interest_allocation_type(event: CashEvent) -> str:
    text = event.description.upper()
    if "SYEP" in text or "STOCK YIELD" in text:
        return "syep_interest"
    return "credit_interest"


def cash_income_type(event: CashEvent) -> str:
    if event.kind == "dividend":
        return "dividend"
    if event.kind == "interest":
        return interest_allocation_type(event)
    if event.kind == "withholding" and withholding_bucket(event) == "dividend":
        return "dividend_withholding"
    if event.kind == "withholding":
        return f"{interest_allocation_type(event)}_withholding"
    return event.kind


def load_country_allocations(root: Path, warnings: list[str]) -> dict[tuple[str, str, str], CountryAllocation]:
    allocation_path = root / "datasources" / "country_allocation.csv"
    if not allocation_path.exists():
        draft_path = root / "datasources" / "country_allocation_draft.csv"
        if draft_path.exists():
            allocation_path = draft_path
            warnings.append("Użyto datasources/country_allocation_draft.csv jako roboczego źródła alokacji PIT/ZG.")
        else:
            warnings.append("Brak datasources/country_allocation.csv; pominięto gotowe sumy PIT/ZG.")
            return {}

    allocations: dict[tuple[str, str, str], CountryAllocation] = {}
    with allocation_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            broker = (row.get("broker") or "").strip()
            symbol = canonical_symbol((row.get("symbol") or "").strip())
            income_type = (row.get("income_type") or "").strip()
            country = (row.get("recommended_pitzg_country") or "").strip()
            if not broker or not income_type or not country:
                continue
            allocation = CountryAllocation(
                scope=(row.get("scope") or "").strip(),
                broker=broker,
                symbol=symbol,
                income_type=income_type,
                listing_exchange=(row.get("listing_exchange") or "").strip(),
                country=country,
                country_name=(row.get("recommended_country_name") or country).strip(),
                confidence=(row.get("confidence") or "").strip(),
                review_required=(row.get("review_required") or "").strip().lower() in {"yes", "true", "1"},
            )
            allocations[(broker, symbol, income_type)] = allocation
            if not symbol:
                allocations[(broker, "", income_type)] = allocation
    return allocations


def find_allocation(
    allocations: dict[tuple[str, str, str], CountryAllocation],
    broker: str,
    symbol: str,
    income_type: str,
) -> CountryAllocation | None:
    symbol = canonical_symbol(symbol)
    return allocations.get((broker, symbol, income_type)) or allocations.get((broker, "", income_type))


def pitzg_bucket(
    totals: dict[tuple[int, str], PitzgTotal],
    year: int,
    allocation: CountryAllocation,
) -> PitzgTotal:
    key = (year, allocation.country)
    if key not in totals:
        totals[key] = PitzgTotal(year=year, country=allocation.country, country_name=allocation.country_name)
    return totals[key]


def build_pitzg_totals(
    realized: list[RealizedLot],
    cash_events: list[CashEvent],
    allocations: dict[tuple[str, str, str], CountryAllocation],
    warnings: list[str],
) -> list[PitzgTotal]:
    if not allocations:
        return []

    totals: dict[tuple[int, str], PitzgTotal] = {}
    warned: set[tuple[str, str, str, int, str]] = set()

    def warn_once(broker: str, symbol: str, income_type: str, year: int, reason: str) -> None:
        key = (broker, symbol, income_type, year, reason)
        if key not in warned:
            warnings.append(f"PIT/ZG: {reason}: {year} {broker} {symbol or '-'} {income_type}.")
            warned.add(key)

    for item in realized:
        allocation = find_allocation(allocations, item.broker, item.symbol, "capital_gain")
        if not allocation:
            warn_once(item.broker, item.symbol, "capital_gain", item.year, "brak alokacji kraju")
            continue
        if allocation.review_required:
            warn_once(item.broker, item.symbol, "capital_gain", item.year, "alokacja kraju wymaga przeglądu i została wyłączona z gotowych sum")
            continue
        bucket = pitzg_bucket(totals, item.year, allocation)
        bucket.capital_gain_revenue_pln += item.proceeds_pln
        bucket.capital_gain_income_pln += item.gain_pln

    for event in cash_events:
        if event.kind not in {"dividend", "interest", "withholding"}:
            continue
        income_type = cash_income_type(event)
        allocation = find_allocation(allocations, event.broker, event.symbol, income_type)
        if not allocation:
            warn_once(event.broker, event.symbol, income_type, event.event_date.year, "brak alokacji kraju")
            continue
        if allocation.review_required:
            warn_once(event.broker, event.symbol, income_type, event.event_date.year, "alokacja kraju wymaga przeglądu i została wyłączona z gotowych sum")
            continue
        bucket = pitzg_bucket(totals, event.event_date.year, allocation)
        if event.kind == "dividend":
            bucket.dividend_gross_pln += event.base_pln
        elif event.kind == "interest":
            bucket.interest_gross_pln += event.base_pln
        else:
            bucket.foreign_tax_paid_pln += -event.base_pln

    return sorted(totals.values(), key=lambda item: (item.year, item.country))


def canonical_symbol(symbol: str) -> str:
    symbol = symbol.strip()
    if symbol.startswith("202505302035553STS"):
        return "3STS"
    return symbol


def apply_3sts_split(lots: dict[str, deque[OpenLot]], warnings: list[str]) -> None:
    old_symbol = "3STS"
    new_symbol = "3STE"
    old_lots = lots.get(old_symbol)
    if not old_lots:
        return
    moved = Decimal("0")
    converted: deque[OpenLot] = deque()
    while old_lots:
        lot = old_lots.popleft()
        converted_qty = lot.quantity / Decimal("150")
        moved += lot.quantity
        converted.append(
            OpenLot(
                broker=lot.broker,
                symbol=new_symbol,
                quantity=converted_qty,
                open_date=lot.open_date,
                cost_pln=lot.cost_pln,
                cost_original=lot.cost_original,
                currency=lot.currency,
                source=lot.source,
            )
        )
    lots[new_symbol].extend(converted)
    warnings.append(f"Informacja: zastosowano scalenie odwrotne 3STS z 2025-06-02: {moved} starych jednostek zamieniono na {moved / Decimal('150')} jednostek 3STE.")


def fallback_key(fallback: BasisFallback) -> tuple[str, date]:
    return (fallback.symbol, fallback.close_date)


def calculate_fifo(
    trades: list[Trade],
    rates: ExchangeRates,
    warnings: list[str],
    basis_fallbacks: list[BasisFallback] | None = None,
) -> tuple[list[RealizedLot], list[OpenLot], list[RateUse]]:
    realized: list[RealizedLot] = []
    rate_uses: list[RateUse] = []
    lots: dict[str, deque[OpenLot]] = defaultdict(deque)
    split_done = False
    fallback_lots: dict[tuple[str, date], deque[BasisFallback]] = defaultdict(deque)
    for fallback in basis_fallbacks or []:
        fallback_lots[fallback_key(fallback)].append(fallback)
    sorted_trades = sorted(trades, key=lambda item: (item.trade_date, item.source_order, item.symbol))

    for trade in sorted_trades:
        if not split_done and trade.trade_date >= SPLIT_EFFECTIVE_DATE:
            apply_3sts_split(lots, warnings)
            split_done = True
        symbol = canonical_symbol(trade.symbol)
        try:
            amount_pln, rate_use = rates.convert(abs(trade.net_amount), trade.currency, trade.trade_date)
            if rate_use:
                rate_uses.append(rate_use)
        except KeyError as exc:
            warnings.append(f"Skipped trade {trade.source} {trade.trade_date} {trade.symbol}: {exc}")
            continue

        if trade.quantity > 0:
            lots[symbol].append(
                OpenLot(
                    broker=trade.broker,
                    symbol=symbol,
                    quantity=trade.quantity,
                    open_date=trade.trade_date,
                    cost_pln=amount_pln,
                    cost_original=abs(trade.net_amount),
                    currency=trade.currency,
                    source=trade.source,
                )
            )
            continue

        remaining = abs(trade.quantity)
        proceeds_total_pln = amount_pln
        proceeds_total_original = abs(trade.net_amount)
        while remaining > 0:
            if not lots[symbol]:
                fallback_queue = fallback_lots.get((symbol, trade.trade_date), deque())
                if fallback_queue:
                    fallback = fallback_queue[0]
                    matched_qty = min(remaining, fallback.quantity)
                    fallback_ratio = matched_qty / fallback.quantity
                    sell_ratio = matched_qty / abs(trade.quantity)
                    fallback_basis_original = fallback.basis_original * fallback_ratio
                    fallback_cost_date = fallback.cost_date or fallback.close_date
                    try:
                        fallback_cost_pln, fallback_rate = rates.convert(fallback_basis_original, fallback.currency, fallback_cost_date)
                        if fallback_rate:
                            rate_uses.append(fallback_rate)
                    except KeyError as exc:
                        warnings.append(f"Nie można użyć przeniesionego kosztu dla {symbol} z dnia {trade.trade_date}: {exc}")
                        fallback_cost_pln = Decimal("0")
                    proceeds_pln = proceeds_total_pln * sell_ratio
                    proceeds_original = proceeds_total_original * sell_ratio
                    note = "koszt przeniesiony z podsumowania IBKR"
                    if fallback.cost_date_source and fallback.cost_date_source != "data transferu ACATS":
                        note = f"{note}; data nabycia z {fallback.cost_date_source}"
                    realized.append(
                        RealizedLot(
                            broker=trade.broker,
                            source=fallback.source,
                            year=trade.trade_date.year,
                            symbol=symbol,
                            quantity=matched_qty,
                            open_date=fallback_cost_date,
                            close_date=trade.trade_date,
                            cost_pln=fallback_cost_pln,
                            proceeds_pln=proceeds_pln,
                            gain_pln=proceeds_pln - fallback_cost_pln,
                            cost_original=fallback_basis_original,
                            proceeds_original=proceeds_original,
                            cost_currency=fallback.currency,
                            proceeds_currency=trade.currency,
                            note=note,
                        )
                    )
                    fallback.quantity -= matched_qty
                    fallback.basis_original -= fallback_basis_original
                    remaining -= matched_qty
                    if fallback.cost_date_source == "data transferu ACATS":
                        warnings.append(
                            f"Użyto przeniesionego kosztu dla sprzedaży {symbol} z dnia {trade.trade_date}: "
                            f"{matched_qty} szt. z {Path(fallback.source).name}; "
                            f"brak pierwotnej daty nabycia, koszt przeliczono kursem z daty transferu ACATS."
                        )
                    if fallback.quantity <= Decimal("0.00000001"):
                        fallback_queue.popleft()
                    continue
                warnings.append(f"Sprzedaż bez dopasowanego kosztu potraktowana jako zerowy koszt: {trade.trade_date} {trade.broker} {symbol}, ilość {remaining}.")
                realized.append(
                    RealizedLot(
                        broker=trade.broker,
                        source=trade.source,
                        year=trade.trade_date.year,
                        symbol=symbol,
                        quantity=remaining,
                        open_date=trade.trade_date,
                        close_date=trade.trade_date,
                        cost_pln=Decimal("0"),
                        proceeds_pln=proceeds_total_pln * (remaining / abs(trade.quantity)),
                        gain_pln=proceeds_total_pln * (remaining / abs(trade.quantity)),
                        cost_original=Decimal("0"),
                        proceeds_original=proceeds_total_original * (remaining / abs(trade.quantity)),
                        cost_currency=trade.currency,
                        proceeds_currency=trade.currency,
                        note="unmatched sell",
                    )
                )
                break
            lot = lots[symbol][0]
            matched_qty = min(remaining, lot.quantity)
            lot_ratio = matched_qty / lot.quantity
            sell_ratio = matched_qty / abs(trade.quantity)
            cost_pln = lot.cost_pln * lot_ratio
            cost_original = lot.cost_original * lot_ratio
            proceeds_pln = proceeds_total_pln * sell_ratio
            proceeds_original = proceeds_total_original * sell_ratio
            realized.append(
                RealizedLot(
                    broker=trade.broker,
                    source=trade.source,
                    year=trade.trade_date.year,
                    symbol=symbol,
                    quantity=matched_qty,
                    open_date=lot.open_date,
                    close_date=trade.trade_date,
                    cost_pln=cost_pln,
                    proceeds_pln=proceeds_pln,
                    gain_pln=proceeds_pln - cost_pln,
                    cost_original=cost_original,
                    proceeds_original=proceeds_original,
                    cost_currency=lot.currency,
                    proceeds_currency=trade.currency,
                    note="FIFO",
                )
            )
            lot.quantity -= matched_qty
            lot.cost_pln -= cost_pln
            lot.cost_original -= cost_original
            remaining -= matched_qty
            if lot.quantity <= Decimal("0.00000001"):
                lots[symbol].popleft()

    if not split_done:
        apply_3sts_split(lots, warnings)

    open_lots = [lot for symbol_lots in lots.values() for lot in symbol_lots if lot.quantity > 0]
    return realized, open_lots, rate_uses


def load_report_data(root: Path) -> ReportData:
    rates = ExchangeRates.load(root / "exchange-rate")
    warnings: list[str] = []
    ignored: list[dict[str, str]] = []
    ibkr_dir = root / "datasources" / "ibkr"
    tasty_dir = root / "datasources" / "tastytrade"
    year_end_open_lots: dict[int, list[OpenLot]] = {}

    if not annual_activity_files(ibkr_dir):
        raise FileNotFoundError(f"Brak rocznych Activity Statement CSV IBKR w {ibkr_dir}")
    trades, cash_events, activity_ignored, basis_fallbacks, year_end_open_lots = parse_ibkr_activity_files(ibkr_dir)
    confirmation_lots = parse_tastytrade_email_confirmation_lots(tasty_dir)
    basis_fallbacks = apply_email_confirmation_dates_to_fallbacks(basis_fallbacks, confirmation_lots)
    ignored.extend(activity_ignored)
    trades = dedupe_trades(trades)

    rate_uses: list[RateUse] = []
    for event in cash_events:
        if event.event_date.year not in rates.years:
            continue
        try:
            event.base_pln, event.rate_use = rates.convert(event.amount, event.currency, event.event_date)
            if event.rate_use:
                rate_uses.append(event.rate_use)
        except KeyError as exc:
            warnings.append(f"Skipped cash event {event.source} {event.event_date} {event.description}: {exc}")

    for trade in trades:
        try:
            pln, _ = rates.convert(abs(trade.net_amount), trade.currency, trade.trade_date)
            trade.net_amount_pln = pln if trade.net_amount >= 0 else -pln
        except KeyError:
            pass

    ibkr_realized, open_lots, trade_rate_uses = calculate_fifo(trades, rates, warnings, basis_fallbacks)
    tasty_realized, tasty_rate_uses = parse_tastytrade(tasty_dir, rates, warnings)
    converted_year_end_lots = convert_year_end_open_lots(year_end_open_lots, rates, warnings)
    realized = [*ibkr_realized, *tasty_realized]
    allocations = load_country_allocations(root, warnings)
    pitzg_totals = build_pitzg_totals(realized, cash_events, allocations, warnings)
    rate_uses.extend(trade_rate_uses)
    rate_uses.extend(tasty_rate_uses)
    years = sorted(year for year in rates.years if any(item.year == year for item in realized) or any(event.event_date.year == year for event in cash_events))

    return ReportData(
        years=years,
        trades=trades,
        ignored=ignored,
        cash_events=cash_events,
        realized=realized,
        open_lots=open_lots,
        rate_uses=rate_uses,
        warnings=warnings,
        year_end_open_lots=converted_year_end_lots,
        pitzg_totals=pitzg_totals,
        country_allocations=allocations,
    )


def fmt_money(value: Decimal, suffix: str = "zł") -> str:
    formatted = f"{q2(value):,.2f}".replace(",", " ").replace(".", ",")
    return f"{formatted} {suffix}" if suffix else formatted


def money_tone(value: Decimal) -> str:
    if value < 0:
        return "loss"
    if value > 0:
        return "profit"
    return "neutral"


def fmt_dec(value: Decimal) -> str:
    normalized = value.normalize()
    return format(normalized, "f")


def fmt_amount(value: Decimal) -> str:
    return f"{q2(value):,.2f}".replace(",", " ").replace(".", ",")


def side_label(side: str) -> str:
    return {"buy": "kupno", "sell": "sprzedaż"}.get(side, side)


def bucket_label(bucket: str) -> str:
    return {"dividend": "dywidenda", "interest": "odsetki"}.get(bucket, bucket)


def h(value: object) -> str:
    return html.escape(str(value))


def badge(value: object, tone: str = "muted") -> str:
    return SafeHtml(f'<span class="badge badge-{h(tone)}">{h(value)}</span>')


def allocation_country_label(allocation: CountryAllocation | None) -> str:
    if not allocation:
        return ""
    return f"{allocation.country_name} ({allocation.country})"


def allocation_exchange_label(allocation: CountryAllocation | None) -> str:
    if not allocation:
        return ""
    return allocation.listing_exchange


def table(headers: list[str], rows: list[list[object]], table_id: str = "", money_columns: set[int] | None = None) -> str:
    money_columns = money_columns or set()
    body = []
    ident = f' id="{h(table_id)}"' if table_id else ""
    if not rows:
        return '<div class="empty-state">Brak danych w tej sekcji.</div>'
    body.append(f'<table{ident} class="data-table"><thead><tr>')
    for index, header in enumerate(headers):
        klass = ' class="num"' if index in money_columns else ""
        body.append(f'<th{klass} data-sort-col="{index}" tabindex="0">{h(header)}</th>')
    body.append("</tr></thead><tbody>")
    for row in rows:
        body.append("<tr>")
        for index, cell in enumerate(row):
            classes = ["num"] if index in money_columns else []
            if index in money_columns and str(cell).strip().startswith("-"):
                classes.append("loss")
            klass = f' class="{" ".join(classes)}"' if classes else ""
            body.append(f"<td{klass}>{cell if isinstance(cell, SafeHtml) else h(cell)}</td>")
        body.append("</tr>")
    body.append("</tbody></table>")
    return "".join(body)


class SafeHtml(str):
    pass


def yearly_summary(data: ReportData, year: int) -> dict[str, Decimal]:
    realized = [item for item in data.realized if item.year == year]
    events = [event for event in data.cash_events if event.event_date.year == year]
    proceeds = sum((item.proceeds_pln for item in realized), Decimal("0"))
    costs = sum((item.cost_pln for item in realized), Decimal("0"))
    gain = proceeds - costs
    dividends = sum((event.base_pln for event in events if event.kind == "dividend"), Decimal("0"))
    interest = sum((event.base_pln for event in events if event.kind == "interest"), Decimal("0"))
    dividend_withholding = sum((event.base_pln for event in events if event.kind == "withholding" and withholding_bucket(event) == "dividend"), Decimal("0"))
    interest_withholding = sum((event.base_pln for event in events if event.kind == "withholding" and withholding_bucket(event) == "interest"), Decimal("0"))
    return {
        "proceeds": proceeds,
        "costs": costs,
        "gain": gain,
        "capital_tax": max(Decimal("0"), gain * TAX_RATE),
        "dividends": dividends,
        "interest": interest,
        "dividend_withholding": max(Decimal("0"), -dividend_withholding),
        "interest_withholding": max(Decimal("0"), -interest_withholding),
        "dividend_tax_due": max(Decimal("0"), dividends * TAX_RATE - max(Decimal("0"), -dividend_withholding)),
        "interest_tax_due": max(Decimal("0"), interest * TAX_RATE - max(Decimal("0"), -interest_withholding)),
    }


def metric_card(label: str, value: Decimal, hint: str = "", emphasis: bool = False) -> str:
    tone = money_tone(value)
    hint_html = f"<small>{h(hint)}</small>" if hint else ""
    return f"""
    <div class="metric metric-{tone}{' metric-primary' if emphasis else ''}">
      <span>{h(label)}</span>
      <strong>{fmt_money(value)}</strong>
      {hint_html}
    </div>
    """


FIRST_VISIBLE_YEAR = 2025


def render_report(data: ReportData) -> str:
    year_sections = []
    year_nav = []
    visible_years = [y for y in data.years if y >= FIRST_VISIBLE_YEAR]
    for year in data.years:
        summary = yearly_summary(data, year)
        total_due = summary["capital_tax"] + summary["dividend_tax_due"] + summary["interest_tax_due"]
        if year in visible_years:
            year_nav.append(f"<button data-year='year-{year}'>{year}</button>")
        realized = [item for item in data.realized if item.year == year]
        trades = [trade for trade in data.trades if trade.trade_date.year == year]
        events = [event for event in data.cash_events if event.event_date.year == year]
        open_lots = data.year_end_open_lots.get(year) or [lot for lot in data.open_lots if lot.open_date.year <= year]
        open_lots = sorted(open_lots, key=lambda item: (item.broker, item.symbol, item.open_date, item.quantity))
        pitzg_totals = [item for item in data.pitzg_totals if item.year == year]
        rates = sorted(
            {use for use in data.rate_uses if use.requested_date.year == year},
            key=lambda item: (item.requested_date, item.currency, item.rate_date),
        )

        primary_cards = "".join(
            [
                metric_card("Przychód", summary["proceeds"], "suma przychodów ze sprzedaży", True),
                metric_card("Koszty", summary["costs"], "koszty uzyskania przychodów", True),
                metric_card("Dochód/strata", summary["gain"], "przychód minus koszty", True),
                metric_card("Podatek od zysków kapitałowych", summary["capital_tax"], "19% dodatniego dochodu", True),
            ]
        )
        income_cards = "".join(
            [
                metric_card("Dywidendy", summary["dividends"], "przychód brutto w PLN"),
                metric_card("Podatek od dywidend pobrany za granicą", summary["dividend_withholding"], "kwota zaliczona w rozliczeniu"),
                metric_card("Dopłata podatku od dywidend", summary["dividend_tax_due"], "po podatku pobranym za granicą"),
                metric_card("Odsetki", summary["interest"], "przychód brutto w PLN"),
                metric_card("Podatek od odsetek pobrany za granicą", summary["interest_withholding"], "kwota zaliczona w rozliczeniu"),
                metric_card("Dopłata podatku od odsetek", summary["interest_tax_due"], "po podatku pobranym za granicą"),
            ]
        )
        tabs = [
            (
                "realized",
                "Rozliczone transakcje",
                table(
                    ["Broker", "Symbol", "Giełda", "Kraj", "Ilość", "Otwarcie", "Zamknięcie", "Koszt", "Przychód", "Dochód/strata", "Uwagi"],
                    [
                        [
                            badge(item.broker),
                            badge(item.symbol, "symbol"),
                            allocation_exchange_label(find_allocation(data.country_allocations, item.broker, item.symbol, "capital_gain")),
                            allocation_country_label(find_allocation(data.country_allocations, item.broker, item.symbol, "capital_gain")),
                            fmt_dec(item.quantity),
                            item.open_date,
                            item.close_date,
                            fmt_money(item.cost_pln),
                            fmt_money(item.proceeds_pln),
                            fmt_money(item.gain_pln),
                            item.note,
                        ]
                        for item in realized
                    ],
                    money_columns={7, 8, 9},
                ),
            ),
            (
                "trades",
                "Transakcje",
                table(
                    ["Broker", "Data", "Strona", "Symbol", "Giełda", "Kraj", "Ilość", "Cena", "Kwota netto", "Kwota w PLN", "Źródło"],
                    [
                        [
                            badge(item.broker),
                            item.trade_date,
                            badge(side_label(item.side), "buy" if item.side == "buy" else "sell"),
                            badge(item.symbol, "symbol"),
                            allocation_exchange_label(find_allocation(data.country_allocations, item.broker, item.symbol, "capital_gain")),
                            allocation_country_label(find_allocation(data.country_allocations, item.broker, item.symbol, "capital_gain")),
                            fmt_dec(item.quantity),
                            f"{fmt_amount(item.price)} {item.currency}",
                            f"{fmt_amount(item.net_amount)} {item.currency}",
                            fmt_money(item.net_amount_pln),
                            Path(item.source).name,
                        ]
                        for item in trades
                    ],
                    money_columns={7, 8, 9},
                ),
            ),
            (
                "dividends",
                "Dywidendy",
                table(
                    ["Data", "Symbol", "Kraj", "Kwota", "Kwota w PLN", "Opis"],
                    [
                        [
                            event.event_date,
                            badge(event.symbol, "symbol"),
                            allocation_country_label(find_allocation(data.country_allocations, event.broker, event.symbol, "dividend")),
                            f"{fmt_amount(event.amount)} {event.currency}",
                            fmt_money(event.base_pln),
                            event.description,
                        ]
                        for event in events
                        if event.kind == "dividend"
                    ],
                    money_columns={3, 4},
                ),
            ),
            (
                "interest",
                "Odsetki",
                table(
                    ["Data", "Kraj", "Kwota", "Kwota w PLN", "Opis"],
                    [
                        [
                            event.event_date,
                            allocation_country_label(find_allocation(data.country_allocations, event.broker, event.symbol, cash_income_type(event))),
                            f"{fmt_amount(event.amount)} {event.currency}",
                            fmt_money(event.base_pln),
                            event.description,
                        ]
                        for event in events
                        if event.kind == "interest"
                    ],
                    money_columns={2, 3},
                ),
            ),
            (
                "withholding",
                "Podatek pobrany za granicą",
                table(
                    ["Data", "Kategoria", "Symbol", "Kwota", "Kwota w PLN", "Opis"],
                    [[event.event_date, badge(bucket_label(withholding_bucket(event))), badge(event.symbol, "symbol"), f"{fmt_amount(event.amount)} {event.currency}", fmt_money(event.base_pln), event.description] for event in events if event.kind == "withholding"],
                    money_columns={3, 4},
                ),
            ),
            (
                "pitzg",
                "PIT/ZG kraje",
                table(
                    ["Kraj", "Przychód kapitałowy", "Dochód kapitałowy", "Dywidendy brutto", "Odsetki brutto", "Podatek zapłacony za granicą"],
                    [
                        [
                            f"{item.country_name} ({item.country})",
                            fmt_money(item.capital_gain_revenue_pln),
                            fmt_money(item.capital_gain_income_pln),
                            fmt_money(item.dividend_gross_pln),
                            fmt_money(item.interest_gross_pln),
                            fmt_money(item.foreign_tax_paid_pln),
                        ]
                        for item in pitzg_totals
                    ],
                    money_columns={1, 2, 3, 4, 5},
                ),
            ),
            (
                "rates",
                "Kursy walut",
                table(
                    ["Data operacji", "Data kursu", "Waluta", "Kurs"],
                    [[item.requested_date, item.rate_date, badge(item.currency, "currency"), item.rate] for item in rates],
                ),
            ),
            (
                "ignored",
                "Pominięte operacje",
                table(
                    ["Data", "Typ", "Opis", "Źródło"],
                    [[item.get("date", ""), badge(item.get("type", "")), item.get("description", ""), Path(item.get("source", "")).name] for item in data.ignored if str(item.get("date", "")).startswith(str(year))],
                ),
            ),
            (
                "open-start",
                "Otwarte pozycje na początek roku",
                table(
                    ["Broker", "Symbol", "Ilość", "Stan na", "Koszt wg brokera w PLN", "Koszt oryginalny"],
                    [[badge(lot.broker), badge(lot.symbol, "symbol"), fmt_dec(lot.quantity), lot.open_date, fmt_money(lot.cost_pln), f"{fmt_amount(lot.cost_original)} {lot.currency}"] for lot in sorted(data.year_end_open_lots.get(year - 1, []), key=lambda item: (item.broker, item.symbol, item.open_date, item.quantity))],
                    money_columns={4, 5},
                ),
            ),
            (
                "open",
                "Otwarte pozycje na koniec roku",
                table(
                    ["Broker", "Symbol", "Ilość", "Stan na", "Koszt wg brokera w PLN", "Koszt oryginalny"],
                    [[badge(lot.broker), badge(lot.symbol, "symbol"), fmt_dec(lot.quantity), lot.open_date, fmt_money(lot.cost_pln), f"{fmt_amount(lot.cost_original)} {lot.currency}"] for lot in open_lots],
                    money_columns={4, 5},
                ),
            ),
        ]
        nav = "".join(f"<button data-tab='{year}-{key}'>{label}</button>" for key, label, _ in tabs)
        panels = "".join(f"<section class='tab-panel table-wrap' id='{year}-{key}'>{content}</section>" for key, _, content in tabs)
        year_warnings = [warning for warning in data.warnings if str(year) in warning]
        warning_html = "".join(f"<li>{h(warning)}</li>" for warning in year_warnings) or "<li>Brak ostrzeżeń dla tego roku.</li>"
        warning_class = "notice notice-ok" if not year_warnings else "notice notice-warning"
        if year in visible_years:
            auto_active = "active" if year == visible_years[-1] else ""
            year_sections.append(
                f"""
            <section class="year year-panel {auto_active}" id="year-{year}">
              <div class="section-heading">
                <div>
                  <span class="eyebrow">Rok podatkowy</span>
                  <h2>{year}</h2>
                </div>
                <div class="tax-due">
                  <span>Szacowany podatek razem</span>
                  <strong>{fmt_money(total_due)}</strong>
                </div>
              </div>
              <section class="summary-block">
                <h3>Rozliczenie zysków kapitałowych</h3>
                <div class="metrics metrics-primary">{primary_cards}</div>
              </section>
              <section class="summary-block">
                <h3>Dywidendy i odsetki</h3>
                <div class="metrics">{income_cards}</div>
              </section>
              <details open class="{warning_class}"><summary>Ostrzeżenia jakości danych</summary><ul>{warning_html}</ul></details>
              <nav class="tabs">{nav}</nav>
              {panels}
            </section>
            """
            )

    global_warnings = "".join(f"<li>{h(item)}</li>" for item in data.warnings) or "<li>Brak ostrzeżeń.</li>"
    global_warning_class = "notice notice-ok" if not data.warnings else "notice notice-warning"
    return f"""<!doctype html>
<html lang="pl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Raport PIT-38/PIT-8C</title>
<style>
:root {{
  color-scheme: light;
  --bg: #f3f5f7;
  --paper: #ffffff;
  --ink: #17212b;
  --muted: #647181;
  --line: #d9e0e7;
  --line-soft: #e9edf2;
  --accent: #18456f;
  --accent-soft: #eaf1f8;
  --profit: #16734a;
  --loss: #b42318;
  --warning: #9a5b00;
  --warning-bg: #fff7e6;
  --ok: #1d6b4f;
  --ok-bg: #eef8f4;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, Segoe UI, sans-serif;
  color: var(--ink);
  background: var(--bg);
  font-variant-numeric: tabular-nums;
}}
a {{ color: inherit; }}
.report-header {{
  padding: 30px clamp(18px, 2vw, 32px) 22px;
  background: linear-gradient(180deg, #ffffff 0%, #f8fafc 100%);
  border-bottom: 1px solid var(--line);
}}
.header-inner, main {{ max-width: 1920px; margin: 0 auto; }}
.title-row {{ display: flex; justify-content: space-between; gap: 18px; align-items: flex-start; }}
h1, h2, h3 {{ margin: 0; line-height: 1.15; letter-spacing: 0; }}
h1 {{ font-size: clamp(25px, 3vw, 36px); }}
h2 {{ font-size: 26px; }}
h3 {{ font-size: 15px; color: #273645; }}
main {{ padding: 24px clamp(18px, 2vw, 32px) 48px; }}
.note {{ max-width: 920px; margin: 10px 0 0; color: var(--muted); }}
.eyebrow {{ display: block; margin-bottom: 5px; color: var(--muted); font-size: 11px; font-weight: 750; letter-spacing: .08em; text-transform: uppercase; }}
.metrics {{ display: grid; gap: 12px; margin: 18px 0; }}
.metrics {{ grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); }}
.metrics-primary {{ grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); }}
.metric {{
  display: block;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 8px;
  box-shadow: 0 1px 2px rgba(20, 32, 43, .04);
}}
.metric strong {{ display: block; margin-top: 3px; font-size: 22px; line-height: 1.2; }}
.metric small {{ display: block; margin-top: 4px; color: var(--muted); }}
.metric {{ padding: 14px 15px; }}
.metric span {{ color: var(--muted); font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: .04em; }}
.metric-primary {{ border-color: #c7d6e5; background: linear-gradient(180deg, #ffffff 0%, #fbfdff 100%); }}
.profit {{ color: var(--profit); }}
.loss {{ color: var(--loss); }}
.neutral {{ color: inherit; }}
.year {{
  margin-top: 24px;
  padding: clamp(16px, 3vw, 24px);
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 8px;
  box-shadow: 0 2px 8px rgba(20, 32, 43, .04);
}}
.year-panel {{ display: none; }}
.year-panel.active {{ display: block; }}
.section-heading {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 20px; margin-bottom: 18px; }}
.tax-due {{ min-width: 240px; padding: 13px 15px; border: 1px solid #c7d6e5; border-radius: 8px; background: var(--accent-soft); text-align: right; }}
.tax-due span {{ display: block; color: var(--muted); font-size: 12px; font-weight: 700; text-transform: uppercase; }}
.tax-due strong {{ display: block; margin-top: 3px; color: var(--accent); font-size: 23px; }}
.summary-block {{ margin-top: 18px; }}
.year-tabs, .tabs {{ display: flex; gap: 8px; flex-wrap: wrap; }}
.year-tabs {{ margin: 20px 0 0; padding: 4px; background: #eef3f7; border: 1px solid var(--line); border-radius: 8px; width: fit-content; max-width: 100%; }}
.tabs {{ margin: 20px 0 12px; }}
button {{ font: inherit; }}
.year-tabs button, .tabs button {{
  border: 1px solid transparent;
  background: transparent;
  border-radius: 6px;
  color: #344252;
  cursor: pointer;
  font-weight: 700;
}}
.year-tabs button {{ padding: 9px 16px; }}
.tabs button {{ padding: 8px 11px; background: #f7fafc; border-color: var(--line); }}
.year-tabs button.active, .tabs button.active {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
.tab-panel {{ display: none; }}
.tab-panel.active {{ display: block; }}
.table-wrap {{ overflow: auto; border: 1px solid var(--line); border-radius: 8px; background: var(--paper); }}
.data-table {{ border-collapse: separate; border-spacing: 0; width: 100%; min-width: 760px; background: var(--paper); }}
th, td {{ border-bottom: 1px solid var(--line-soft); padding: 8px 10px; text-align: left; vertical-align: top; }}
tbody tr:nth-child(even) td {{ background: #fbfcfe; }}
tbody tr:hover td {{ background: #f4f8fc; }}
th.num, td.num {{ text-align: right; white-space: nowrap; }}
th {{ position: sticky; top: 0; background: #edf3f8; color: #334155; z-index: 1; font-size: 12px; text-transform: uppercase; letter-spacing: .035em; cursor: pointer; user-select: none; }}
th::after {{ content: "↕"; margin-left: 6px; color: #8190a1; font-size: 10px; }}
th.sort-asc::after {{ content: "↑"; color: var(--accent); }}
th.sort-desc::after {{ content: "↓"; color: var(--accent); }}
td {{ color: #22303d; }}
.badge {{ display: inline-block; max-width: 24ch; min-height: 22px; padding: 2px 7px; border-radius: 999px; border: 1px solid #d7dde4; background: #f6f8fa; color: #344252; font-size: 12px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; vertical-align: middle; }}
.badge-symbol {{ background: #eef4fb; border-color: #cbdced; color: #18456f; }}
.badge-currency {{ background: #eef8f4; border-color: #cce6da; color: #1d6b4f; }}
.badge-buy {{ background: #eef8f4; border-color: #cce6da; color: #16734a; }}
.badge-sell {{ background: #fff1ef; border-color: #f4c7c2; color: #b42318; }}
.notice {{ margin: 16px 0 0; border-radius: 8px; padding: 11px 13px; }}
.notice-warning {{ background: var(--warning-bg); border: 1px solid #f0d08a; color: #523400; }}
.notice-ok {{ background: var(--ok-bg); border: 1px solid #bfdfd2; color: #173d31; }}
summary {{ cursor: pointer; font-weight: 750; }}
details ul {{ margin: 10px 0 0; padding-left: 20px; }}
.empty-state {{ padding: 22px; color: var(--muted); background: #fbfcfd; border: 1px dashed #cbd5df; border-radius: 8px; }}
@media (max-width: 720px) {{
  .title-row, .section-heading {{ display: block; }}
  .report-meta, .tax-due {{ width: 100%; min-width: 0; margin-top: 14px; text-align: left; }}
  .year-tabs {{ width: 100%; }}
  .year-tabs button {{ flex: 1 0 auto; }}
}}
@media print {{
  body {{ background: #fff; font-size: 11px; }}
  .report-header, main {{ padding: 0; max-width: none; }}
  .report-header {{ border-bottom: 1px solid #999; margin-bottom: 14px; }}
  .year {{ box-shadow: none; break-inside: avoid; border-color: #aaa; padding: 12px; }}
  .year-panel {{ display: block !important; }}
  .year-tabs, .tabs {{ display: none; }}
  .tab-panel {{ display: block !important; overflow: visible; margin-top: 10px; }}
  .table-wrap {{ border: 0; overflow: visible; }}
  .data-table {{ min-width: 0; font-size: 10px; }}
  th {{ position: static; }}
  .year-card, .metric, .tax-due {{ box-shadow: none; }}
}}
</style>
</head>
<body>
<header class="report-header">
  <div class="header-inner">
    <div class="title-row">
      <div>
        <span class="eyebrow">Pomocnicze wyliczenie podatkowe</span>
        <h1>Pomocniczy raport PIT-38/PIT-8C</h1>
        <p class="note">Wygenerowano z lokalnych plików CSV brokerów i tabel kursów NBP. To pomocnicze wyliczenie z audytem danych, nie porada podatkowa.</p>
      </div>
    </div>
    {f'<nav class="year-tabs" aria-label="Lata podatkowe">{"".join(year_nav)}</nav>' if len(visible_years) > 1 else ''}
  </div>
</header>
<main>
  <details class="{global_warning_class}"><summary>Wszystkie ostrzeżenia</summary><ul>{global_warnings}</ul></details>
  {''.join(year_sections)}
</main>
<script>
const yearButtons = [...document.querySelectorAll('.year-tabs button')];
const yearPanels = [...document.querySelectorAll('.year-panel')];
function activateYear(id) {{
  yearButtons.forEach((button) => button.classList.toggle('active', button.dataset.year === id));
  yearPanels.forEach((panel) => panel.classList.toggle('active', panel.id === id));
}}
if (yearButtons.length) activateYear(yearButtons[yearButtons.length - 1].dataset.year);
yearButtons.forEach((button) => button.addEventListener('click', () => activateYear(button.dataset.year)));

document.querySelectorAll('.year').forEach((year) => {{
  const buttons = [...year.querySelectorAll('.tabs button')];
  const panels = [...year.querySelectorAll('.tab-panel')];
  function activate(id) {{
    buttons.forEach((button) => button.classList.toggle('active', button.dataset.tab === id));
    panels.forEach((panel) => panel.classList.toggle('active', panel.id === id));
  }}
  if (buttons.length) activate(buttons[0].dataset.tab);
  buttons.forEach((button) => button.addEventListener('click', () => activate(button.dataset.tab)));
}});

function sortableValue(text) {{
  const value = text.trim();
  if (/^\\d{{4}}-\\d{{2}}-\\d{{2}}$/.test(value)) return Date.parse(value);
  const numeric = value
    .replace(/\\s/g, '')
    .replace(/zł|PLN|USD|EUR|GBP/gi, '')
    .replace(',', '.');
  if (/^-?\\d+(\\.\\d+)?$/.test(numeric)) return Number(numeric);
  return value.toLocaleLowerCase('pl');
}}

document.querySelectorAll('.data-table').forEach((table) => {{
  table.querySelectorAll('th').forEach((header, columnIndex) => {{
    function sortTable() {{
      const body = table.tBodies[0];
      const current = header.classList.contains('sort-asc') ? 'asc' : header.classList.contains('sort-desc') ? 'desc' : '';
      const direction = current === 'asc' ? 'desc' : 'asc';
      table.querySelectorAll('th').forEach((item) => item.classList.remove('sort-asc', 'sort-desc'));
      header.classList.add(direction === 'asc' ? 'sort-asc' : 'sort-desc');
      const rows = [...body.rows];
      rows.sort((left, right) => {{
        const a = sortableValue(left.cells[columnIndex]?.textContent || '');
        const b = sortableValue(right.cells[columnIndex]?.textContent || '');
        const result = typeof a === 'number' && typeof b === 'number'
          ? a - b
          : String(a).localeCompare(String(b), 'pl', {{ numeric: true }});
        return direction === 'asc' ? result : -result;
      }});
      rows.forEach((row) => body.appendChild(row));
    }}
    header.addEventListener('click', sortTable);
    header.addEventListener('keydown', (event) => {{
      if (event.key === 'Enter' || event.key === ' ') {{
        event.preventDefault();
        sortTable();
      }}
    }});
  }});
}});
</script>
</body>
</html>
"""


def generate(root: Path, output: Path) -> ReportData:
    data = load_report_data(root)
    output.write_text(render_report(data), encoding="utf-8")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."), help="Project root containing datasources/ and exchange-rate/")
    parser.add_argument("--output", type=Path, default=Path("report.html"), help="HTML report path")
    args = parser.parse_args()
    data = generate(args.root, args.output)
    print(f"Wrote {args.output} for years: {', '.join(map(str, data.years))}")
    if data.warnings:
        print(f"Warnings: {len(data.warnings)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
