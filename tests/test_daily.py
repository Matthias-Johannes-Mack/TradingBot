"""Offline checks for today's result: which day a number belongs to, and what is unknown."""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main
from app import daily
from app.broker import BrokerError
from app.performance import record_fill, summary
from app.tax import TaxSettings


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


# 2026-09-21 is a Monday. New York 09:30-16:00 is 15:30-22:00 in Berlin (13:30-20:00 UTC).
MONDAY_OPEN = utc("2026-09-21T15:00:00")


def session(day, closes="16:00"):
    return {"date": day, "open": "09:30", "close": closes}


class Broker:
    def __init__(self, equity="101100", last_equity="100000", days=("2026-09-17", "2026-09-18", "2026-09-21"), **account):
        self.account_data = {"currency": "USD", "equity": equity, "last_equity": last_equity, **account}
        self.days = [day if isinstance(day, dict) else session(day) for day in days]
        self.error = None
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def account(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.account_data

    def calendar(self, start, end):
        return [item for item in self.days if start.isoformat() <= item["date"] <= end.isoformat()]


def rate():
    return {"usd_per_eur": "1.10", "reference_date": datetime.now(timezone.utc).date().isoformat()}


def crypto(change="2.50", realized="1.00", trades=()):
    return lambda _path: {"available": change is not None, "change_eur": change, "realized_eur": realized, "trades": list(trades)}


class DailyCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.sqlite"

    def today(self, broker=None, *, now=MONDAY_OPEN, rate_provider=rate, crypto_today=None):
        broker = broker or Broker()
        return daily.today(self.path, lambda: broker, rate_provider, crypto_today or crypto(), now=now)

    def trade(self, name, sold_at, *, buy="100", sell="90", fx=None):
        """A losing round trip by default: EUR 10 lost, so the tax estimate stays zero."""
        fx = {"usd_per_eur": "1"} if fx is None else fx
        for side, price, at in (("buy", buy, "2026-01-02T15:00:00Z"), ("sell", sell, sold_at)):
            record_fill(self.path, {"id": f"{name}-{side}", "symbol": "NVDA", "side": side, "filled_qty": "1",
                                    "filled_avg_price": price, "filled_at": at},
                        plan_id=name, fx=fx or None, tax_settings=TaxSettings())


class StockChangeTests(DailyCase):
    def test_gain_and_total(self):
        result = self.today()
        stocks = result["stocks"]
        self.assertEqual((stocks["available"], stocks["change_eur"], stocks["change_pct"], stocks["equity_eur"], stocks["error"]),
                         (True, "1000.00", "1.10", "91909.09", None))
        self.assertEqual((result["date"], result["timezone"], result["total_eur"], result["complete"]),
                         ("2026-09-21", "Europe/Berlin", "1002.50", True))
        for text in ("18.09.2026", "21.09.2026", "still open", "before tax", "manual paper trades", "open positions"):
            self.assertIn(text, stocks["basis"])

    def test_loss(self):
        result = self.today(Broker(equity="98900"), crypto_today=crypto("-3.00"))
        self.assertEqual((result["stocks"]["change_eur"], result["stocks"]["change_pct"]), ("-1000.00", "-1.10"))
        self.assertEqual(result["total_eur"], "-1003.00")

    def test_after_the_close_the_number_still_belongs_to_today(self):
        stocks = self.today(now=utc("2026-09-21T21:00:00"))["stocks"]  # 23:00 in Berlin.
        self.assertEqual(stocks["change_eur"], "1000.00")
        self.assertIn("(closed)", stocks["basis"])

    def test_before_the_open_yesterdays_move_is_not_repeated(self):
        broker = Broker(last_equity="100000")
        stocks = self.today(broker, now=utc("2026-09-21T13:29:59"))["stocks"]
        self.assertEqual((stocks["available"], stocks["change_eur"], stocks["change_pct"]), (True, "0.00", "0.00"))
        self.assertIn("has not opened yet", stocks["basis"])
        self.assertIn("18.09.2026", stocks["basis"])
        self.assertEqual(self.today(broker, now=utc("2026-09-21T13:30:00"))["stocks"]["change_eur"], "1000.00")

    def test_weekend_and_holiday(self):
        for now, days in ((utc("2026-09-20T15:00:00"), ("2026-09-17", "2026-09-18")),
                          (utc("2026-12-25T16:00:00"), ("2026-12-23", session("2026-12-24", "13:00")))):
            with self.subTest(now=now):
                stocks = self.today(Broker(days=days), now=now)["stocks"]
                self.assertEqual((stocks["available"], stocks["change_eur"]), (True, "0.00"))
                self.assertIn("weekend or holiday", stocks["basis"])

    def test_berlin_midnight_starts_a_new_day_while_new_york_is_still_on_the_old_one(self):
        broker = Broker(days=("2026-09-18", "2026-09-21", "2026-09-22"))
        before = self.today(broker, now=utc("2026-09-21T21:59:59"))
        after = self.today(broker, now=utc("2026-09-21T22:00:00"))
        self.assertEqual((before["date"], before["stocks"]["change_eur"]), ("2026-09-21", "1000.00"))
        self.assertEqual((after["date"], after["stocks"]["change_eur"]), ("2026-09-22", "0.00"))

    def test_open_time_follows_new_york_when_only_europe_has_changed_its_clocks(self):
        # Europe left summer time on 25 October 2026, the US a week later: the open is 14:30 in Berlin.
        broker = Broker(days=("2026-10-23", "2026-10-26"))
        self.assertEqual(self.today(broker, now=utc("2026-10-26T13:29:00"))["stocks"]["change_eur"], "0.00")
        self.assertEqual(self.today(broker, now=utc("2026-10-26T13:31:00"))["stocks"]["change_eur"], "1000.00")


class UnavailableTests(DailyCase):
    def assert_stocks_unknown(self, result):
        stocks = result["stocks"]
        self.assertEqual((stocks["available"], stocks["change_eur"], stocks["change_pct"], stocks["equity_eur"]),
                         (False, None, None, None))
        self.assertTrue(stocks["error"])
        self.assertEqual((result["total_eur"], result["complete"]), ("2.50", False))

    def test_broker_down_or_without_keys(self):
        broker = Broker()
        broker.error = BrokerError("Alpaca could not be reached.", 503)
        result = self.today(broker)
        self.assert_stocks_unknown(result)
        self.assertEqual(result["stocks"]["error"], "Alpaca could not be reached.")

        def no_keys():
            raise BrokerError("Add APCA_API_KEY_ID", 503)
        self.assert_stocks_unknown(daily.today(self.path, no_keys, rate, crypto(), now=MONDAY_OPEN))

    def test_missing_or_invalid_fx(self):
        def down():
            raise BrokerError("ECB unavailable", 503)
        for provider in (down, lambda: None, lambda: {"usd_per_eur": "NaN", "reference_date": "2026-09-21"},
                         lambda: {"usd_per_eur": "1.1", "reference_date": "2020-01-01"}):
            with self.subTest(provider=provider):
                result = self.today(rate_provider=provider)
                self.assert_stocks_unknown(result)
                self.assertIn("EUR/USD", result["stocks"]["error"])

    def test_malformed_account_or_calendar_is_never_zero(self):
        for broker in (Broker(equity="NaN"), Broker(equity=None), Broker(last_equity=None), Broker(last_equity="0"),
                       Broker(currency="EUR"), Broker(days=()), Broker(days=({"date": "2026-09-21"},))):
            with self.subTest(account=broker.account_data, days=broker.days):
                self.assert_stocks_unknown(self.today(broker))

    def test_crypto_unavailable_or_broken(self):
        def broken(_path):
            raise RuntimeError("no table")
        for provider in (crypto(None), broken, lambda _path: {}, crypto("NaN"),
                         crypto(trades=[{"at": "bad", "symbol": "BTC-EUR", "net_eur": "1"}])):
            with self.subTest(provider=provider), patch.object(daily.logging, "exception"):
                result = self.today(crypto_today=provider)
                self.assertEqual((result["crypto"]["available"], result["crypto"]["change_eur"]), (False, None))
                self.assertEqual((result["total_eur"], result["complete"]), ("1000.00", False))

    def test_nothing_available_has_no_total(self):
        result = self.today(Broker(equity=None), crypto_today=crypto(None))
        self.assertEqual((result["total_eur"], result["complete"]), (None, False))


class RealisedTests(DailyCase):
    def test_realised_is_shown_but_not_added_to_the_total(self):
        self.trade("a", "2026-09-21T14:00:00Z")
        result = self.today(crypto_today=crypto(trades=[{"at": "2026-09-21T14:30:00Z", "symbol": "BTC-EUR", "net_eur": "1.00"}]))
        self.assertEqual((result["stocks"]["realized_net_eur"], result["stocks"]["closed_trades"]), ("-10.00", 1))
        self.assertEqual((result["stocks"]["change_eur"], result["total_eur"]), ("1000.00", "1002.50"))
        self.assertEqual([(item["kind"], item["symbol"], item["net_eur"]) for item in result["trades"]],
                         [("crypto", "BTC-EUR", "1.00"), ("stock", "NVDA", "-10.00")])

    def test_realised_survives_a_broker_outage(self):
        self.trade("a", "2026-09-21T14:00:00Z")
        stocks = self.today(Broker(equity=None))["stocks"]
        self.assertEqual((stocks["available"], stocks["realized_net_eur"]), (False, "-10.00"))

    def test_more_than_fifty_trades_are_all_counted(self):
        for index in range(60):
            self.trade(f"t{index}", f"2026-09-21T14:{index:02d}:00Z")
        self.assertEqual(len(summary(self.path)["trades"]), 50)
        result = self.today()
        self.assertEqual((result["stocks"]["closed_trades"], result["stocks"]["realized_net_eur"]), (60, "-600.00"))
        self.assertEqual(len(result["trades"]), 60)

    def test_berlin_day_edges(self):
        for name, at in (("before", "2026-09-20T21:59:59Z"), ("first", "2026-09-20T22:00:00Z"),
                         ("last", "2026-09-21T21:59:59Z"), ("after", "2026-09-21T22:00:00Z")):
            self.trade(name, at)
        self.assertEqual(self.today()["stocks"]["closed_trades"], 2)

    def test_clock_change_days_last_25_and_23_hours(self):
        # 25 October 2026 runs from 22:00 UTC to 23:00 UTC; 29 March 2026 from 23:00 UTC to 22:00 UTC.
        for name, at in (("a", "2026-10-24T21:59:59Z"), ("b", "2026-10-24T22:00:00Z"), ("c", "2026-10-25T22:59:59Z"),
                         ("d", "2026-10-25T23:00:00Z"), ("e", "2026-03-28T22:59:59Z"), ("f", "2026-03-28T23:00:00Z"),
                         ("g", "2026-03-29T21:59:59Z"), ("h", "2026-03-29T22:00:00Z")):
            self.trade(name, at)
        for now in (utc("2026-10-25T12:00:00"), utc("2026-03-29T12:00:00")):
            with self.subTest(now=now):
                self.assertEqual(self.today(now=now)["stocks"]["closed_trades"], 2)

    def test_sale_with_unknown_result_is_reported_not_counted_as_zero(self):
        self.trade("known", "2026-09-21T14:00:00Z")
        self.trade("unknown", "2026-09-21T14:05:00Z", fx={})
        self.trade("older", "2026-09-18T14:05:00Z", fx={})
        result = self.today()
        self.assertEqual(result["stocks"]["closed_trades"], 1)
        self.assertTrue(any(note.startswith("1 stock sale(s)") for note in result["notes"]))


class ApiTests(DailyCase):
    def setUp(self):
        super().setUp()
        self.broker = Broker()
        daily._cache = None
        for target, name, value in ((main, "AUTOMATION_DB", self.path), (main, "AlpacaPaperBroker", lambda: self.broker),
                                    (main, "ecb_rate", rate), (main.crypto, "today", crypto())):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_polling_shares_one_broker_call_for_fifteen_seconds(self):
        client = TestClient(main.app)
        with patch.object(daily.time, "monotonic", return_value=100.0) as clock:
            for _ in range(3):
                self.assertEqual(client.get("/api/today").status_code, 200)
            self.assertEqual(self.broker.calls, 1)
            clock.return_value = 115.0
            client.get("/api/today")
        self.assertEqual(self.broker.calls, 2)

    def test_outage_is_http_200_and_cached_too(self):
        self.broker.error = BrokerError("Alpaca could not be reached.", 503)
        client = TestClient(main.app)
        for _ in range(2):
            response = client.get("/api/today")
            self.assertEqual(response.status_code, 200)
            self.assertEqual((response.json()["stocks"]["available"], response.json()["total_eur"]), (False, "2.50"))
        self.assertEqual(self.broker.calls, 1)

    def test_crypto_worker_runs_with_the_app_unless_switched_off(self):
        for value, starts in (("on", 1), ("off", 0)):
            with self.subTest(value=value), patch.object(main, "AutomationWorker"), patch.object(main, "ResearchWorker"), \
                    patch.object(main.crypto, "CryptoWorker") as worker, patch.dict("os.environ", {"GUARDRAIL_CRYPTO": value}):
                with TestClient(main.app):
                    worker.assert_called_once_with(self.path)
                    self.assertEqual(worker.return_value.start.call_count, starts)
                    worker.return_value.stop.assert_not_called()
                worker.return_value.stop.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
