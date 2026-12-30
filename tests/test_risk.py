"""Offline checks for entry sizing, account exposure, and persistent loss limits."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import risk
from app.broker import BrokerError


D = Decimal


def settings(**overrides):
    values = {
        "budget_eur_per_position": D("500"),
        "max_total_exposure_eur": D("2500"),
        "max_risk_eur_per_position": D("25"),
        "estimated_buy_fee_eur": D("0"),
        "estimated_sell_fee_eur": D("0"),
        "entry_limit_buffer_bps": 10,
        "hard_floor_pct": 8,
        "max_daily_loss_eur": D("100"),
        "max_drawdown_pct": 5,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def empty_portfolio(**overrides):
    return {"exposure_eur": D("0"), "reserved_usd": D("0"), "symbols": set(), **overrides}


class PortfolioBroker:
    def __init__(self, positions=None, orders=None, trade=None):
        self.positions = positions or []
        self.orders = orders or []
        self.trade = trade or {"p": "100", "t": datetime.now(timezone.utc).isoformat()}
        self.trade_calls = []

    def all_positions(self):
        return self.positions

    def all_open_orders(self):
        return self.orders

    def latest_trade(self, symbol):
        self.trade_calls.append(symbol)
        return self.trade


class EntrySizingTests(unittest.TestCase):
    def test_cash_only_even_if_margin_buying_power_is_large(self):
        result = risk.size_entry(D("100"), D("1"), {"cash": "250", "buying_power": "100000"},
                                 settings(max_risk_eur_per_position=D("1000")),
                                 empty_portfolio(reserved_usd=D("100")))
        self.assertEqual(result["qty"], 1)
        self.assertEqual(result["limit_usd"], D("100.10"))
        self.assertLessEqual(result["cost_eur"], D("150"))
        with self.assertRaises(BrokerError):
            risk.size_entry(D("100"), D("1"), {"cash": "0", "buying_power": "100000"},
                            settings(), empty_portfolio())

    def test_limit_price_is_rounded_up_and_budget_includes_buy_fee(self):
        result = risk.size_entry(D("33.333"), D("1.1"), {"cash": "10000"},
                                 settings(budget_eur_per_position=D("100"), estimated_buy_fee_eur=D("10"),
                                          max_risk_eur_per_position=D("1000")), empty_portfolio())
        self.assertEqual(result["limit_usd"], D("33.37"))
        self.assertEqual(result["qty"], 2)
        self.assertEqual(result["cost_eur"], D("66.74") / D("1.1") + D("10"))
        self.assertLessEqual(result["cost_eur"], D("100"))

    def test_stop_risk_budget_includes_both_fees(self):
        result = risk.size_entry(D("100"), D("1"), {"cash": "10000"},
                                 settings(estimated_buy_fee_eur=D("2"), estimated_sell_fee_eur=D("3")),
                                 empty_portfolio())
        # 8.008 estimated loss per share + 5 round-trip fees permits only two shares.
        self.assertEqual(result["qty"], 2)
        self.assertEqual(result["stop_risk_eur"], D("21.016"))
        self.assertLessEqual(result["stop_risk_eur"], D("25"))

    def test_total_exposure_headroom_limits_new_purchase(self):
        result = risk.size_entry(D("100"), D("1"), {"cash": "10000"}, settings(),
                                 empty_portfolio(exposure_eur=D("2350")))
        self.assertEqual(result["qty"], 1)
        self.assertLessEqual(result["cost_eur"] + D("2350"), D("2500"))
        with self.assertRaises(BrokerError):
            risk.size_entry(D("100"), D("1"), {"cash": "10000"}, settings(),
                            empty_portfolio(exposure_eur=D("2500")))

    def test_fees_exceeding_risk_or_budget_block_entry(self):
        for configured in (
            settings(estimated_sell_fee_eur=D("26")),
            settings(estimated_buy_fee_eur=D("500")),
        ):
            with self.subTest(settings=configured), self.assertRaises(BrokerError):
                risk.size_entry(D("100"), D("1"), {"cash": "10000"}, configured, empty_portfolio())

    def test_missing_or_invalid_cash_blocks_entry(self):
        for account in ({}, {"cash": "NaN"}, {"cash": "Infinity"}, {"cash": "bad"}, {"cash": None}):
            with self.subTest(account=account), self.assertRaises(BrokerError):
                risk.size_entry(D("100"), D("1"), account, settings(), empty_portfolio())

    def test_invalid_price_or_fx_blocks_entry(self):
        for price, fx in ((D("0"), D("1")), (D("-1"), D("1")), (D("NaN"), D("1")),
                          (D("Infinity"), D("1")), (D("100"), D("0")), (D("100"), D("-1")),
                          (D("100"), D("NaN")), (D("100"), D("Infinity"))):
            with self.subTest(price=price, fx=fx), self.assertRaises(BrokerError):
                risk.size_entry(price, fx, {"cash": "10000"}, settings(), empty_portfolio())


class ExposureTests(unittest.TestCase):
    def test_manual_short_and_pending_exposure_all_count(self):
        broker = PortfolioBroker(
            positions=[{"symbol": "MANUAL", "market_value": "1100"},
                       {"symbol": "SHORT", "market_value": "-220"}],
            orders=[{"symbol": "LIMIT", "side": "buy", "qty": "10", "filled_qty": "2", "limit_price": "55"},
                    {"symbol": "MARKET", "side": "buy", "qty": "2", "filled_qty": "0", "limit_price": None},
                    {"symbol": "NOTIONAL", "side": "buy", "notional": "330"},
                    {"symbol": "IGNORED_SELL", "side": "sell", "qty": "100", "limit_price": "1"}])
        result = risk.portfolio(broker, D("1.1"))
        self.assertEqual(result["reserved_usd"], D("974"))  # 440 limit + 204 buffered market + 330 notional
        self.assertEqual(result["exposure_eur"], D("2294") / D("1.1"))
        self.assertEqual(result["symbols"], {"MANUAL", "SHORT", "LIMIT", "MARKET", "NOTIONAL"})
        self.assertEqual(broker.trade_calls, ["MARKET"])

    def test_truncated_order_snapshot_and_stale_market_price_block_entry(self):
        with self.assertRaisesRegex(BrokerError, "complete exposure"):
            risk.portfolio(PortfolioBroker(orders=[{"side": "sell"}] * 500), D("1"))
        order = {"symbol": "NVDA", "side": "buy", "qty": "2"}
        stale = {"p": "100", "t": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()}
        with self.assertRaises(BrokerError):
            risk.portfolio(PortfolioBroker(orders=[order], trade=stale), D("1"))

    def test_bad_or_missing_position_valuation_is_not_treated_as_zero(self):
        for position in ({"symbol": "NVDA"}, {"symbol": "NVDA", "market_value": "NaN"},
                         {"symbol": "NVDA", "market_value": "bad"}, {"market_value": "100"}):
            with self.subTest(position=position), self.assertRaises(BrokerError):
                risk.portfolio(PortfolioBroker(positions=[position]), D("1"))

    def test_invalid_pending_reservation_is_not_ignored(self):
        for fields in ({"qty": "NaN", "limit_price": "10"}, {"qty": "2", "limit_price": "NaN"},
                       {"qty": "2", "limit_price": "-1"}, {"notional": "bad"}, {}):
            order = {"symbol": "NVDA", "side": "buy", **fields}
            with self.subTest(order=order), self.assertRaises(BrokerError):
                risk.portfolio(PortfolioBroker(orders=[order]), D("1"))
        zero_trade = {"p": "0", "t": datetime.now(timezone.utc).isoformat()}
        with self.assertRaises(BrokerError):
            risk.portfolio(PortfolioBroker(orders=[{"symbol": "NVDA", "side": "buy", "qty": "2"}],
                                            trade=zero_trade), D("1"))


class CircuitTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "risk.sqlite"

    def check(self, equity, at, configured=None):
        with patch.object(risk, "datetime", wraps=datetime) as clock:
            clock.now.return_value = at
            return risk.circuit(self.path, {"equity": str(equity)}, D("1"), configured or settings())

    def test_daily_halt_persists_after_recovery_and_uses_new_york_day(self):
        first = datetime(2026, 9, 21, 23, tzinfo=timezone.utc)  # Still Sep 21 in New York.
        configured = settings(max_drawdown_pct=50)
        self.assertEqual(self.check(1000, first, configured), [])
        self.assertIn("Daily", self.check(900, first + timedelta(minutes=1), configured)[0])
        self.assertIn("Daily", self.check(1000, first + timedelta(minutes=2), configured)[0])
        # A new UTC date must not reset the US-day lock.
        self.assertIn("Daily", self.check(1000, first + timedelta(hours=2), configured)[0])
        self.assertEqual(self.check(1000, first + timedelta(hours=6), configured), [])

    def test_drawdown_halt_tracks_peak_and_needs_explicit_reset(self):
        at = datetime(2026, 9, 21, 15, tzinfo=timezone.utc)
        configured = settings(max_daily_loss_eur=D("1000"))
        self.assertEqual(self.check(1000, at, configured), [])
        self.assertEqual(self.check(1100, at + timedelta(minutes=1), configured), [])
        self.assertIn("drawdown", self.check(1045, at + timedelta(minutes=2), configured)[0])
        self.assertIn("drawdown", self.check(1200, at + timedelta(days=1), configured)[0])
        risk.reset_circuit(self.path)
        self.assertEqual(self.check(1200, at + timedelta(days=1, minutes=1), configured), [])

    def test_invalid_equity_does_not_initialize_or_reset_guard(self):
        for account in ({}, {"equity": "0"}, {"equity": "NaN"}, {"equity": "bad"}, {"equity": None}):
            with self.subTest(account=account), self.assertRaises(BrokerError):
                risk.circuit(self.path, account, D("1"), settings())


class FxTests(unittest.TestCase):
    def test_current_and_seven_day_old_reference_pass(self):
        now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
        with patch.object(risk, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            for age in (0, 3, 7):
                self.assertEqual(risk.checked_rate({"usd_per_eur": "1.1",
                                                   "reference_date": (now - timedelta(days=age)).date().isoformat()}), D("1.1"))

    def test_stale_future_and_malformed_references_fail_closed(self):
        now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
        with patch.object(risk, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            invalid = [{}, {"usd_per_eur": "1.1", "reference_date": "2026-09-13"},
                       {"usd_per_eur": "1.1", "reference_date": "2026-09-22"},
                       {"usd_per_eur": "1.1", "reference_date": "not a date"}]
            invalid += [{"usd_per_eur": value, "reference_date": "2026-09-21"}
                        for value in ("0", "-1", "NaN", "Infinity", "bad", None)]
            for rate in invalid:
                with self.subTest(rate=rate), self.assertRaises(BrokerError):
                    risk.checked_rate(rate)


if __name__ == "__main__":
    unittest.main()
