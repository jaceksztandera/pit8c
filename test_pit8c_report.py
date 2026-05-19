import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from pit8c_report import (
    BasisFallback,
    CashEvent,
    CountryAllocation,
    ExchangeRates,
    RealizedLot,
    Trade,
    apply_email_confirmation_dates_to_fallbacks,
    build_pitzg_totals,
    calculate_fifo,
    load_country_allocations,
    parse_tastytrade_email_confirmation_lots,
)


class Pit8cReportTests(unittest.TestCase):
    def test_exchange_rates_use_previous_available_table_date(self) -> None:
        rates = ExchangeRates.load(Path("exchange-rate"))
        amount, use = rates.convert(Decimal("10"), "USD", date(2025, 1, 7))
        self.assertEqual(amount, Decimal("41.512"))
        self.assertIsNotNone(use)
        self.assertEqual(use.rate_date, date(2025, 1, 3))

    def test_fifo_matches_cross_year_purchase_to_next_year_sale(self) -> None:
        rates = ExchangeRates.load(Path("exchange-rate"))
        warnings: list[str] = []
        trades = [
            Trade("Test", "fixture", "b1", date(2024, 12, 2), "ABC", Decimal("10"), "USD", Decimal("5"), Decimal("-50")),
            Trade("Test", "fixture", "s1", date(2025, 1, 3), "ABC", Decimal("-4"), "USD", Decimal("7"), Decimal("28")),
        ]

        realized, open_lots, _ = calculate_fifo(trades, rates, warnings)

        self.assertEqual(len(realized), 1)
        self.assertEqual(realized[0].quantity, Decimal("4"))
        self.assertEqual(realized[0].open_date, date(2024, 12, 2))
        self.assertEqual(realized[0].close_date, date(2025, 1, 3))
        self.assertEqual(len(open_lots), 1)
        self.assertEqual(open_lots[0].quantity, Decimal("6"))

    def test_3sts_split_preserves_cost_basis_and_allows_3ste_sale(self) -> None:
        rates = ExchangeRates.load(Path("exchange-rate"))
        warnings: list[str] = []
        trades = [
            Trade("Test", "fixture", "b1", date(2025, 5, 12), "3STS", Decimal("150"), "EUR", Decimal("1"), Decimal("-150")),
            Trade("Test", "fixture", "s1", date(2025, 12, 17), "3STE", Decimal("-1"), "EUR", Decimal("200"), Decimal("200")),
        ]

        realized, open_lots, _ = calculate_fifo(trades, rates, warnings)

        self.assertEqual(len(realized), 1)
        self.assertEqual(realized[0].quantity, Decimal("1"))
        self.assertEqual(open_lots, [])
        self.assertTrue(any("Informacja: zastosowano scalenie odwrotne 3STS" in warning for warning in warnings))

    def test_transferred_basis_fallback_covers_cross_broker_sale(self) -> None:
        rates = ExchangeRates.load(Path("exchange-rate"))
        warnings: list[str] = []
        trades = [
            Trade("IBKR", "fixture", "s1", date(2025, 2, 3), "ABC", Decimal("-100"), "USD", Decimal("48"), Decimal("4800")),
        ]
        fallbacks = [
            BasisFallback("IBKR", "realized-summary", date(2025, 2, 3), "ABC", Decimal("100"), "USD", Decimal("5200")),
        ]

        realized, open_lots, _ = calculate_fifo(trades, rates, warnings, fallbacks)

        self.assertEqual(len(realized), 1)
        self.assertEqual(realized[0].cost_original, Decimal("5200"))
        self.assertEqual(realized[0].note, "koszt przeniesiony z podsumowania IBKR")
        self.assertEqual(open_lots, [])
        self.assertFalse(any("Sprzedaż bez dopasowanego kosztu" in warning for warning in warnings))

    def test_tastytrade_email_confirmation_parser_keeps_remaining_fifo_lots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Sample_Email_Transaction_Confirmation.csv"
            path.write_text(
                "\n".join(
                    [
                        "broker,account_last4,order_id,symbol,side,quantity,price,currency,gross_amount,received_at,filled_at,timezone,source_file",
                        "Tastytrade,0000,1,ABC,BUY,10,5,USD,50,2024-01-02,2024-01-02,UTC,sample.csv",
                        "Tastytrade,0000,2,ABC,BUY,5,6,USD,30,2024-01-03,2024-01-03,UTC,sample.csv",
                        "Tastytrade,0000,3,ABC,SELL,12,7,USD,84,2024-01-04,2024-01-04,UTC,sample.csv",
                    ]
                ),
                encoding="utf-8",
            )
            lots = parse_tastytrade_email_confirmation_lots(Path(directory))

        abc = lots["ABC"]

        self.assertEqual([lot.quantity for lot in abc], [Decimal("3")])
        self.assertEqual([lot.open_date for lot in abc], [date(2024, 1, 3)])
        self.assertEqual([lot.cost_original for lot in abc], [Decimal("18")])
        self.assertTrue(all(lot.source == "sample.csv" for lot in abc))

    def test_email_confirmation_dates_split_transferred_basis(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Sample_Email_Transaction_Confirmation.csv"
            path.write_text(
                "\n".join(
                    [
                        "broker,account_last4,order_id,symbol,side,quantity,price,currency,gross_amount,received_at,filled_at,timezone,source_file",
                        "Tastytrade,0000,1,ABC,BUY,10,5,USD,50,2024-01-02,2024-01-02,UTC,sample.csv",
                        "Tastytrade,0000,2,ABC,BUY,10,8,USD,80,2024-01-03,2024-01-03,UTC,sample.csv",
                    ]
                ),
                encoding="utf-8",
            )
            lots = parse_tastytrade_email_confirmation_lots(Path(directory))
        fallbacks = [
            BasisFallback(
                "IBKR",
                "fixture",
                date(2025, 2, 3),
                "ABC",
                Decimal("15"),
                "USD",
                Decimal("90"),
            ),
        ]

        enriched = apply_email_confirmation_dates_to_fallbacks(fallbacks, lots)

        self.assertEqual([item.quantity for item in enriched], [Decimal("10"), Decimal("5")])
        self.assertEqual([item.cost_date for item in enriched], [date(2024, 1, 2), date(2024, 1, 3)])
        self.assertEqual([item.basis_original for item in enriched], [Decimal("50"), Decimal("40")])
        self.assertTrue(all(item.cost_date_source == "sample.csv" for item in enriched))

    def test_pitzg_builder_warns_and_excludes_missing_country_allocation(self) -> None:
        warnings: list[str] = []
        allocations = load_country_allocations(Path("."), warnings)
        realized = [
            RealizedLot(
                broker="IBKR",
                source="fixture",
                year=2025,
                symbol="UNKNOWN",
                quantity=Decimal("1"),
                open_date=date(2025, 1, 2),
                close_date=date(2025, 1, 3),
                cost_pln=Decimal("90"),
                proceeds_pln=Decimal("100"),
                gain_pln=Decimal("10"),
                cost_original=Decimal("90"),
                proceeds_original=Decimal("100"),
                cost_currency="USD",
                proceeds_currency="USD",
            )
        ]
        events = [
            CashEvent("IBKR", "fixture", "d1", date(2025, 1, 3), "dividend", "UNKNOWN", "USD", Decimal("5"), "UNKNOWN dividend", Decimal("20"))
        ]

        totals = build_pitzg_totals(realized, events, allocations, warnings)

        self.assertEqual(totals, [])
        self.assertTrue(any("brak alokacji kraju" in warning and "UNKNOWN" in warning for warning in warnings))

    def test_pitzg_foreign_tax_uses_net_withholding_after_reversals(self) -> None:
        warnings: list[str] = []
        allocations = {
            ("IBKR", "ABC", "dividend_withholding"): CountryAllocation("tax", "IBKR", "ABC", "dividend_withholding", "NYSE", "US", "United States", "high", False)
        }
        events = [
            CashEvent("IBKR", "fixture", "w1", date(2025, 1, 3), "withholding", "ABC", "USD", Decimal("-10"), "ABC dividend - US Tax", Decimal("-40")),
            CashEvent("IBKR", "fixture", "w2", date(2025, 1, 3), "withholding", "ABC", "USD", Decimal("2"), "ABC dividend - US Tax", Decimal("8")),
        ]

        totals = build_pitzg_totals([], events, allocations, warnings)

        self.assertEqual(totals[0].foreign_tax_paid_pln, Decimal("32"))


if __name__ == "__main__":
    unittest.main()
