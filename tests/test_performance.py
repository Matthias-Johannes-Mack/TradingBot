import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from app.performance import basis_for_plan, init_db, record_fill, summary
from app.tax import TaxSettings


RATE = {"usd_per_eur": "1", "reference_date": "2025-01-02", "source": "ECB daily reference rate"}


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "performance.sqlite"

    def record(self, identifier, side, quantity, price, *, day=2, hour=10, plan="plan-a", symbol="TSLA", fx=RATE, tax=None):
        record_fill(self.path, {
            "id": identifier, "symbol": symbol, "side": side,
            "filled_qty": str(quantity), "filled_avg_price": str(price),
            "filled_at": f"2025-01-{day:02d}T{hour:02d}:00:00Z",
        }, plan_id=plan, fx=fx, tax_settings=tax or TaxSettings(), reason="Test exit", score=65)

    def test_empty_ledger_and_zero_fill(self):
        self.record("zero", "buy", 0, 100)
        result = summary(self.path)
        self.assertEqual(result["closed_trades"], 0)
        self.assertEqual(result["net_eur"], "0.00")
        self.assertIsNone(result["profit_factor"])
        self.assertIsNone(result["win_rate_pct"])
        self.assertEqual(result["series"], [])
        self.assertIsNone(basis_for_plan(self.path, "plan-a"))

    def test_complete_round_trip_and_idempotence(self):
        for _ in range(3):
            self.record("buy", "buy", 2, 100)
            self.record("sell", "sell", 2, 120, day=3)
        result = summary(self.path)
        self.assertEqual(result["closed_trades"], 1)
        self.assertEqual(result["gross_eur"], "40.00")
        self.assertEqual(result["fees_eur"], "0.00")
        self.assertEqual(result["tax_eur"], "10.55")
        self.assertEqual(result["net_eur"], "29.45")
        self.assertEqual(result["win_rate_pct"], "100.00")
        self.assertEqual(result["expectancy_eur"], "29.45")
        self.assertEqual(result["max_drawdown_eur"], "0.00")
        self.assertEqual(result["trades"][0]["qty"], "2")
        self.assertIsNone(basis_for_plan(self.path, "plan-a"))

    def test_partial_sell_upserts_cumulative_notional(self):
        tax = TaxSettings(buy_fee_eur=5, sell_fee_eur=2)
        self.record("buy", "buy", 5, 100, tax=tax)
        self.record("sell", "sell", 1, 110, day=3, tax=tax)
        self.assertEqual(summary(self.path)["net_eur"], "5.15")
        self.record("sell", "sell", 2, 115, day=3, hour=11, tax=tax)
        result = summary(self.path)
        self.assertEqual(result["closed_trades"], 1)
        self.assertEqual(result["gross_eur"], "30.00")
        self.assertEqual(result["fees_eur"], "4.00")
        self.assertEqual(result["tax_eur"], "6.86")
        self.assertEqual(result["net_eur"], "19.14")
        remaining = basis_for_plan(self.path, "plan-a")
        self.assertEqual(Decimal(remaining["remaining_qty"]), Decimal("3"))
        self.assertEqual(Decimal(remaining["basis_eur"]), Decimal("303"))

    def test_fifo_fees_allocated_across_partial_closes(self):
        tax = TaxSettings(buy_fee_eur=5, sell_fee_eur=2)
        self.record("buy", "buy", 5, 100, tax=tax)
        self.record("first-sale", "sell", 2, 110, day=3, tax=tax)
        self.record("last-sale", "sell", 3, 120, day=4, tax=tax)
        result = summary(self.path)
        self.assertEqual(result["closed_trades"], 2)
        self.assertEqual(result["gross_eur"], "80.00")
        self.assertEqual(result["fees_eur"], "9.00")
        self.assertEqual(result["tax_eur"], "18.73")
        self.assertEqual(result["net_eur"], "52.27")

    def test_partial_buy_does_not_move_future_fill_ahead_of_prior_lot(self):
        self.record("buy-a", "buy", 1, 100)
        self.record("buy-b", "buy", 1, 110, hour=11)
        self.record("sell-a", "sell", 1, 120, hour=12)
        self.record("buy-a", "buy", 2, 150, hour=13)  # new fill is 200, not 150
        self.record("sell-b", "sell", 1, 120, hour=14)
        result = summary(self.path)
        self.assertEqual(result["gross_eur"], "30.00")
        self.assertEqual(Decimal(basis_for_plan(self.path, "plan-a")["basis_eur"]), Decimal("200"))

    def test_stale_lower_cumulative_quantity_is_ignored(self):
        self.record("buy", "buy", 2, 100)
        self.record("buy", "buy", 1, 80)
        remaining = basis_for_plan(self.path, "plan-a")
        self.assertEqual(remaining["remaining_qty"], "2")
        self.assertEqual(Decimal(remaining["basis_eur"]), Decimal("200"))

    def test_same_quantity_average_price_correction(self):
        self.record("buy", "buy", 2, 100)
        self.record("buy", "buy", 2, 105)
        self.record("sale", "sell", 2, 110, day=3)
        self.assertEqual(summary(self.path)["gross_eur"], "10.00")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM performance_fills").fetchone()[0], 2)

    def test_preserve_first_observed_fx_and_tax(self):
        self.record("buy", "buy", 1, 100, fx={"usd_per_eur": "2"}, tax=TaxSettings(buy_fee_eur=2))
        self.record("buy", "buy", 2, 100, fx=RATE, tax=TaxSettings(buy_fee_eur=40))
        self.record("sell", "sell", 1, 120, day=3, tax=TaxSettings(sell_fee_eur=2))
        self.record("sell", "sell", 2, 120, day=3, hour=11,
                    fx={"usd_per_eur": "2"}, tax=TaxSettings(church_tax_rate_pct=8, sell_fee_eur=40))
        result = summary(self.path)
        self.assertEqual(result["gross_eur"], "140.00")
        self.assertEqual(result["fees_eur"], "4.00")
        self.assertEqual(result["tax_eur"], "35.87")

    def test_missing_buy_fx_stays_missing_and_excludes_sale(self):
        self.record("buy", "buy", 1, 100, fx=None)
        self.record("buy", "buy", 1, 100, fx=RATE)
        self.assertIsNone(basis_for_plan(self.path, "plan-a"))
        self.record("sell", "sell", 1, 120, day=3)
        result = summary(self.path)
        self.assertEqual(result["closed_trades"], 0)
        self.assertEqual(result["excluded_fills"], 2)
        self.assertEqual(result["net_eur"], "0.00")

    def test_missing_sell_fx_consumes_basis_without_fabricated_profit(self):
        self.record("buy", "buy", 1, 100)
        self.record("sell", "sell", 1, 120, day=3, fx=None)
        result = summary(self.path)
        self.assertEqual(result["excluded_fills"], 1)
        self.assertEqual(result["closed_trades"], 0)
        self.assertIsNone(basis_for_plan(self.path, "plan-a"))

    def test_unknown_basis_excludes_entire_partly_unmatched_sale(self):
        self.record("buy", "buy", 1, 100)
        self.record("sell", "sell", 2, 120, day=3)
        result = summary(self.path)
        self.assertEqual(result["closed_trades"], 0)
        self.assertEqual(result["excluded_fills"], 1)
        self.assertEqual(result["net_eur"], "0.00")

    def test_no_matching_across_plans_or_symbols(self):
        self.record("buy", "buy", 1, 100, plan="plan-a")
        self.record("sell-b", "sell", 1, 120, day=3, plan="plan-b")
        self.record("sell-symbol", "sell", 1, 120, day=3, symbol="MSFT")
        result = summary(self.path)
        self.assertEqual(result["closed_trades"], 0)
        self.assertEqual(result["excluded_fills"], 2)
        self.assertEqual(basis_for_plan(self.path, "plan-a")["remaining_qty"], "1")

    def test_unknown_fx_lot_is_not_skipped_in_fifo(self):
        self.record("unknown", "buy", 1, 100, fx=None)
        self.record("known", "buy", 1, 90, hour=11)
        self.record("sell", "sell", 1, 120, day=3)
        result = summary(self.path)
        self.assertEqual(result["closed_trades"], 0)
        self.assertEqual(Decimal(basis_for_plan(self.path, "plan-a")["basis_eur"]), Decimal("90"))

    def test_losses_do_not_generate_tax_credits_and_drawdown_is_realized(self):
        self.record("buy", "buy", 3, 100)
        self.record("win", "sell", 1, 120, day=3)
        self.record("loss", "sell", 1, 90, day=4)
        self.record("loss-two", "sell", 1, 80, day=5)
        result = summary(self.path)
        self.assertEqual(result["tax_eur"], "5.28")
        self.assertEqual(result["net_eur"], "-15.28")
        self.assertEqual(result["profit_factor"], "0.49")
        self.assertEqual(result["max_drawdown_eur"], "30.00")
        self.assertEqual(result["win_rate_pct"], "33.33")
        self.assertEqual(result["expectancy_eur"], "-5.09")
        self.assertEqual([item["net_eur"] for item in result["series"]], ["14.72", "4.72", "-15.28"])

    def test_allowance_not_reused_in_estimated_results(self):
        tax = TaxSettings(remaining_allowance_eur=1000)
        self.record("buy", "buy", 1, 100, tax=tax)
        self.record("sell", "sell", 1, 120, day=3, tax=tax)
        self.assertEqual(summary(self.path)["tax_eur"], "5.28")

    def test_fractional_quantity_uses_decimal(self):
        self.record("buy", "buy", "0.3", "100.10")
        self.record("sell", "sell", "0.1", "110.10", day=3)
        result = summary(self.path)
        self.assertEqual(result["gross_eur"], "1.00")
        self.assertEqual(result["net_eur"], "0.74")
        self.assertEqual(basis_for_plan(self.path, "plan-a")["remaining_qty"], "0.2")

    def test_ownership_change_is_rejected(self):
        self.record("buy", "buy", 1, 100)
        with self.assertRaises(ValueError):
            self.record("buy", "buy", 1, 100, plan="other-plan")

    def test_reopen_persists_and_initial_loss_counts_as_drawdown(self):
        self.record("buy", "buy", 1, 100)
        self.record("sell", "sell", 1, 90, day=3)
        init_db(self.path)
        result = summary(self.path)
        self.assertEqual(result["net_eur"], "-10.00")
        self.assertEqual(result["max_drawdown_eur"], "10.00")
        self.assertEqual(result["profit_factor"], "0.00")


if __name__ == "__main__":
    unittest.main()
