import json
import random
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.crypto import backtest, create_router, live
from app.crypto.engine import RULES, Costs
from app.crypto.feed import HOUR, UNIVERSE, FeedError
from tests.crypto_fakes import D, FakeFeed, candle, history

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def random_market(days, seed=3):
    rng, hourly = random.Random(seed), {}
    for pair in UNIVERSE:
        price, series = 100.0, {}
        for i in range(-84, days * 24):
            price *= 1 + rng.gauss(0, 0.01)
            series[START + HOUR * i] = candle(START + HOUR * i, f"{price:.2f}", f"{rng.uniform(1, 3):.3f}")
        hourly[pair] = series
    return hourly


class ReplayTests(unittest.TestCase):
    def run_replay(self, hourly, key="C", days=10, costs=Costs()):
        end = START + timedelta(days=days)
        return backtest.replay(key, hourly, backtest.score_boundaries(hourly, START, end), START, end, costs)

    def test_deterministic_and_reconciled(self):
        hourly = random_market(10)
        for key in RULES:
            first, second = self.run_replay(hourly, key), self.run_replay(hourly, key)
            self.assertEqual((first.fills, first.decisions, first.daily), (second.fills, second.decisions, second.daily))
            self.assertEqual(first.account.cash, RULES[key].start + sum(f.cash_change for f in first.fills))
        self.assertGreater(len(first.fills), 10)
        report = [backtest.evaluate(hourly, START, START + timedelta(days=10), START) for _ in range(2)]
        self.assertEqual(report[0], report[1])

    def test_later_candle_leaves_earlier_decisions_unchanged(self):
        hourly = random_market(10)
        cut = START + timedelta(days=6)
        before = self.run_replay(hourly, "D")
        for pair in UNIVERSE:
            hourly[pair][cut] = candle(cut, 1, 99)
        after = self.run_replay(hourly, "D")
        self.assertEqual([d for d in before.decisions if d.at <= cut], [d for d in after.decisions if d.at <= cut])
        self.assertEqual([f for f in before.fills if f.at < cut], [f for f in after.fills if f.at < cut])
        self.assertNotEqual(before.daily, after.daily)

    def test_fill_uses_the_open_after_the_decision_and_blocks_the_next_boundary(self):
        hourly = {pair: history(START, 98 if pair == "BTC-EUR" else 100) for pair in UNIVERSE}
        for pair in UNIVERSE:
            hourly[pair].update({START + HOUR * h: candle(START + HOUR * h, 50 + h) for h in range(24)})
        run = self.run_replay(hourly, "C", days=1)
        self.assertEqual((run.fills[0].reference, run.fills[0].at), (D(50), START + timedelta(seconds=1)))
        sale = next(f for f in run.fills if f.side == "sell")
        self.assertEqual((sale.pair, sale.reference, sale.at), ("BTC-EUR", D(54), START + timedelta(hours=4, seconds=2)))
        self.assertFalse([f for f in run.fills if f.side == "buy" and f.at.hour == 4 and f.pair == "BTC-EUR"])

    def test_missing_fill_hour_expires_the_buy_and_open_position_is_marked(self):
        hourly = {pair: history(START, 98 if pair == "BTC-EUR" else 100) for pair in UNIVERSE}
        run = self.run_replay(hourly, "A", days=1)
        self.assertEqual((run.fills, run.account.pending, run.net), ([], {}, D(0)))
        last = START + timedelta(hours=20)
        hourly = {pair: history(last, 98 if pair == "BTC-EUR" else 100, bars=26) for pair in UNIVERSE}
        for pair in UNIVERSE:
            hourly[pair].update({last + HOUR * h: candle(last + HOUR * h, 98) for h in range(4)})
        run = self.run_replay(hourly, "A", days=1)
        self.assertIn("BTC-EUR", run.account.positions)
        self.assertEqual(run.account.closed, 0)
        self.assertLess(run.net, 0)


class ComparisonTests(unittest.TestCase):
    def test_paired_fixture_averages_67_cents(self):
        first = date(2026, 1, 1)
        days = [first + timedelta(days=i) for i in range(3)]

        def curve(*changes):
            values, result = D(1000), {first: D(1000)}
            for day, change in zip(days, changes):
                values += D(change)
                result[day + timedelta(days=1)] = values
            return result
        differences = backtest.daily_differences(curve(2, -4, 1), curve(0, 0, 1), days)
        self.assertEqual([value for _, value in differences], [D(-2), D(4), D(0)])
        self.assertEqual(live.money(sum(value for _, value in differences) / 3), "0.67")

    def test_blocks_never_cross_a_missing_day(self):
        days = [date(2026, 1, 1) + timedelta(days=i) for i in range(13) if i != 6]
        self.assertIsNone(backtest.bootstrap([(day, D(1)) for day in days]))
        whole = [(date(2026, 1, 1) + timedelta(days=i), D(i)) for i in range(40)]
        low, high = backtest.bootstrap(whole)
        self.assertEqual((low, high), backtest.bootstrap(whole))
        self.assertLess(low, D("19.5"))
        self.assertGreater(high, D("19.5"))

    def verdict(self, step, trades=20, net=10, doubled=5, days=40):
        dates = [date(2026, 1, 1) + timedelta(days=i) for i in range(days)]

        class Run:
            def __init__(self, slope, net):
                self.daily = {date(2026, 1, 1) + timedelta(days=i): D(slope) * i for i in range(days + 1)}
                self.net = D(net)
                self.account = type("Account", (), {"closed": trades})
        return backtest.compare("B", {"A": Run(0, 0), "B": Run(step, net)}, {"B": Run(step, doubled)}, dates)["verdict"]

    def test_verdicts(self):
        self.assertEqual(self.verdict(1), "supported")
        self.assertEqual(self.verdict(1, doubled=-1), "not supported")
        self.assertEqual(self.verdict(1, net=-1), "not supported")
        self.assertEqual(self.verdict(-1), "not supported")
        self.assertEqual(self.verdict(0), "inconclusive")
        self.assertEqual(self.verdict(1, trades=9), "inconclusive")
        self.assertEqual(self.verdict(1, days=29), "inconclusive")


class RouterTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "api.sqlite"
        self.feed = FakeFeed()
        self.gate = threading.Event()
        app = FastAPI()
        app.include_router(create_router(lambda: self.path, self.make_feed))
        self.client = TestClient(app)

    def make_feed(self):
        self.gate.wait(10)
        return self.feed

    def finish(self):
        self.gate.set()
        backtest._jobs[self.path.resolve()].join(60)

    def test_status_shape_and_controls(self):
        body = self.client.get("/api/crypto").json()
        self.assertEqual(set(body), {"enabled", "status", "message", "last_checked_at", "next_decision_at", "markets", "accounts", "decisions"})
        self.assertEqual((body["enabled"], body["status"]), (False, "off"))
        self.assertEqual([m["pair"] for m in body["markets"]], list(UNIVERSE))
        self.assertEqual(set(body["markets"][0]), {"pair", "accounts", "price", "price_at", "zscore", "volume_ratio", "candle_end", "stale", "note"})
        self.assertEqual((body["markets"][0]["accounts"], body["markets"][2]["accounts"]), (["A", "B", "C", "D"], ["D"]))
        fields = {"id", "name", "role", "rule", "start_eur", "cash_eur", "equity_eur", "total_pnl_eur", "return_pct", "today_pnl_eur",
                  "today_realized_eur", "closed_trades", "wins", "losses", "win_rate_pct", "max_drawdown_pct", "fees_eur", "paused_until",
                  "positions", "pending", "series"}
        self.assertEqual([set(a) - {"goal"} for a in body["accounts"]], [fields] * 4)
        self.assertEqual(["goal" in a for a in body["accounts"]], [False, False, False, True])
        self.assertEqual(body["accounts"][3]["goal"], {"target_eur": "1000000.00", "progress_pct": "0.0020", "multiple_needed": "50000.0"})
        self.assertIsNone(body["accounts"][0]["win_rate_pct"])

        started = self.client.post("/api/crypto/start").json()
        self.assertEqual((started["enabled"], started["status"]), (True, "running"))
        again = self.client.post("/api/crypto/start").json()
        self.assertEqual(again["accounts"][0]["series"][0], started["accounts"][0]["series"][0])
        for _ in range(2):
            paused = self.client.post("/api/crypto/pause").json()
        self.assertFalse(paused["enabled"])
        self.assertEqual(len(paused["decisions"]), 4)
        self.assertEqual(set(paused["decisions"][0]), {"at", "account", "pair", "action", "reason"})

    def test_series_is_capped(self):
        live.start_experiment(self.path)
        with live.write(self.path) as db:
            db.executemany("INSERT INTO crypto_marks (account, at, kind, equity) VALUES ('A', ?, 'hour', '1000')",
                           [((START + HOUR * i).isoformat(),) for i in range(900)])
        series = self.client.get("/api/crypto").json()["accounts"][0]["series"]
        self.assertEqual(len(series), 200)
        self.assertEqual([p["at"] for p in series], sorted(p["at"] for p in series))

    def test_backtest_lifecycle(self):
        self.assertEqual(self.client.get("/api/crypto/backtest").json(), {"state": "none", "message": None, "result": None})
        self.assertEqual(self.client.post("/api/crypto/backtest", json={"days": 29}).status_code, 422)
        first = self.client.post("/api/crypto/backtest", json={"days": 30})
        self.assertEqual((first.status_code, first.json()), (202, {"started": True}))
        self.assertEqual(self.client.post("/api/crypto/backtest").status_code, 409)
        self.assertEqual(self.client.get("/api/crypto/backtest").json()["state"], "running")
        self.finish()
        body = self.client.get("/api/crypto/backtest").json()
        self.assertEqual(body["state"], "done")
        result = body["result"]
        self.assertEqual(set(result), {"generated_at", "start", "end", "approximation", "scenarios", "comparisons"})
        self.assertEqual([s["cost_multiplier"] for s in result["scenarios"]], [0, 1, 2])
        self.assertEqual([p["name"] for p in result["scenarios"][0]["periods"]], ["development", "holdout"])
        self.assertEqual([a["id"] for a in result["scenarios"][0]["periods"][0]["accounts"]], ["A", "B", "C", "D"])
        self.assertEqual([c["name"] for c in result["comparisons"]], ["B minus A", "C minus A"])
        self.assertEqual({c["verdict"] for c in result["comparisons"]}, {"inconclusive"})
        json.dumps(result)

    def test_backtest_error_and_interruption(self):
        def broken(*_, **__):
            raise FeedError("Coinbase did not answer.")
        self.feed.hourly_confirmed = broken
        self.client.post("/api/crypto/backtest")
        self.finish()
        self.assertEqual(self.client.get("/api/crypto/backtest").json(), {"state": "error", "message": "Coinbase did not answer.", "result": None})
        backtest._store(self.path, "running", None)
        body = self.client.get("/api/crypto/backtest").json()
        self.assertEqual(body["state"], "error")
        self.assertIn("interrupted", body["message"])


if __name__ == "__main__":
    unittest.main()
