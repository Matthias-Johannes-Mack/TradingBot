import unittest
from datetime import datetime, timedelta, timezone

from app.crypto import live, today
from app.crypto.feed import UNIVERSE
from tests.crypto_fakes import D, LiveCase, at


class LiveTests(LiveCase):
    def test_idle_worker_makes_no_request(self):
        live.init_db(self.path)
        self.assertEqual(self.cycle(at()), live.IDLE_SECONDS)
        self.assertEqual(self.feed.calls, 0)

    def test_buy_fills_on_a_later_trade_and_sells_after_four_hours(self):
        self.open_position()
        for key in "ABCD":
            self.assertEqual(list(self.account(key).positions), [] if key == "B" else ["BTC-EUR"])
        self.assertEqual(self.account("A").positions["BTC-EUR"].entry_at, at(second=20))
        self.assertEqual(self.account("D").positions["BTC-EUR"].cost.quantize(D("0.01")), D("5.00"))
        self.cycle(at(4, 0, 19), 100)
        self.assertEqual(self.rows("SELECT * FROM crypto_orders WHERE side = 'sell'"), [])
        self.assertEqual(self.cycle(at(4, 0, 21), 100), live.PENDING_SECONDS)
        self.assertIn("BTC-EUR", self.account("A").positions)            # the submitting poll cannot fill
        self.cycle(at(4, 0, 31), 110)
        account = self.account("A")
        self.assertEqual((account.positions, account.pending, account.closed, account.wins), ({}, {}, 1, 1))
        self.assertEqual(account.cash, 1000 + account.realized)
        self.assertEqual(live.snapshot(self.path, self.now)["status"], "running")

    def test_trade_before_submission_or_too_old_never_fills(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98)
        self.cycle(at(second=10), 100)
        self.cycle(at(second=20))                                         # only the trade already seen
        self.assertEqual(self.account("A").positions, {})
        self.feed.tick(at(second=25), 100)
        self.cycle(at(second=90))                                         # 65 s old when first observed
        self.assertEqual((self.account("A").positions, self.account("A").pending), ({}, {}))
        self.assertIn("The BTC buy expired: nobody traded it within 60 seconds.", self.reasons("A"))
        self.cycle(at(second=100), 100)
        self.assertEqual(self.rows("SELECT * FROM crypto_fills"), [])

    def test_trades_that_do_not_reach_back_to_submission_do_not_fill(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98)
        self.cycle(at(second=10), 100)
        self.feed.complete = False
        self.cycle(at(second=20), 100)
        self.assertEqual(self.account("A").positions, {})
        self.feed.complete = True
        self.cycle(at(second=30), 105)
        self.assertEqual(self.rows("SELECT reference FROM crypto_fills WHERE account = 'A'"), [{"reference": "100"}])

    def test_duplicate_events_and_restart_with_an_open_position(self):
        self.open_position()
        before = self.account("A")
        for second in (21, 22, 23):
            self.restart()
            self.cycle(at(second=second))
        self.assertEqual(self.account("A"), before)
        self.restart()
        self.cycle(at(4, 0, 21), 100)
        self.restart()
        self.cycle(at(4, 0, 31), 100)
        self.cycle(at(4, 0, 32), 100)
        fills = self.rows("SELECT side FROM crypto_fills WHERE account = 'A'")
        self.assertEqual([f["side"] for f in fills], ["buy", "sell"])
        self.assertEqual(len(self.rows("SELECT 1 FROM crypto_decisions WHERE account = 'A' AND boundary = ?", at().isoformat())), 1)

    def test_a_failed_commit_leaves_nothing_behind(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98)
        self.cycle(at(second=10), 100)
        original, live._save = live._save, lambda *_: (_ for _ in ()).throw(RuntimeError("crash"))
        try:
            with self.assertRaises(RuntimeError):
                self.cycle(at(second=20), 100)
        finally:
            live._save = original
        self.assertEqual(self.rows("SELECT * FROM crypto_fills"), [])
        self.assertIn("BTC-EUR", self.account("A").pending)
        self.cycle(at(second=21))
        self.assertEqual(len(self.rows("SELECT * FROM crypto_fills WHERE account = 'A'")), 1)

    def test_overdue_exit_after_downtime_is_sold_once(self):
        self.open_position()
        self.restart()
        self.now = at(9)
        view = live.snapshot(self.path, self.now)
        self.assertEqual(view["status"], "attention")
        self.cycle(at(9), 100)
        self.cycle(at(9, 0, 10), 100)
        self.cycle(at(9, 0, 20), 100)
        self.assertEqual(len(self.rows("SELECT * FROM crypto_fills WHERE account = 'A' AND side = 'sell'")), 1)
        self.assertTrue(any("minutes late" in reason for reason in self.reasons("A")))

    def test_exit_uses_only_its_own_pair(self):
        self.open_position()
        self.feed.down = set(UNIVERSE) - {"BTC-EUR"}
        self.cycle(at(4, 0, 21), 100)
        self.cycle(at(4, 0, 31), 100)
        self.assertEqual(self.account("A").positions, {})

    def test_missed_boundary_is_logged_and_never_traded(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98)
        self.cycle(at(0, 5, 1), 100)
        self.cycle(at(0, 5, 11), 100)
        self.assertEqual(self.rows("SELECT * FROM crypto_orders"), [])
        self.assertEqual(sum("Missed 1 decision time" in reason for reason in self.reasons("A")), 1)

    def test_late_but_within_grace_still_decides(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98)
        self.cycle(at(0, 4), 100)
        self.assertIn("BTC-EUR", self.account("A").pending)

    def test_stale_feed_blocks_its_pair_only(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98, SOL=98)
        self.feed.down = {"BTC-EUR"}
        self.cycle(at(second=10), 100)
        self.assertEqual(self.rows("SELECT * FROM crypto_orders"), [])     # still waiting for BTC
        for second in range(20, 110, 10):
            self.cycle(at(second=second), 100)
        self.assertEqual({r["pair"] for r in self.rows("SELECT pair FROM crypto_orders")}, {"SOL-EUR"})
        self.assertTrue(any("BTC" in reason for reason in self.reasons("A")))
        view = live.snapshot(self.path, at(0, 5))
        self.assertEqual(view["status"], "stale")
        self.assertTrue(view["markets"][0]["stale"])

    def test_newest_missing_hour_is_awaited_then_tolerated(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98)
        late = self.feed.candles["BTC-EUR"].pop(at(-1))
        self.cycle(at(second=10), 100)
        self.cycle(at(second=20), 100)
        self.assertEqual(self.account("A").pending, {})
        self.feed.candles["BTC-EUR"][at(-1)] = late
        self.cycle(at(second=30), 100)
        self.assertIn("BTC-EUR", self.account("A").pending)
        self.assertIsNone(live.snapshot(self.path, self.now)["markets"][0]["note"])

    def test_confirmed_partial_candle_is_flagged(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98)
        del self.feed.candles["BTC-EUR"][at(-10)]
        self.cycle(at(second=10), 100)
        self.assertEqual(self.account("A").pending, {})
        self.cycle(at(second=20), 100)
        self.assertIn("BTC-EUR", self.account("A").pending)
        self.assertIn("Partial", live.snapshot(self.path, self.now)["markets"][0]["note"])

    def test_pause_cancels_buys_but_exits_still_run(self):
        self.open_position()
        live.pause_experiment(self.path, at(1))
        live.pause_experiment(self.path, at(1))
        self.assertEqual(sum("Paused by you" in reason for reason in self.reasons("A")), 1)
        self.cycle(at(4, 0, 21), 100)
        self.cycle(at(4, 0, 31), 100)
        self.assertEqual(self.account("A").positions, {})
        calls = self.feed.calls
        self.assertEqual(self.cycle(at(8)), live.IDLE_SECONDS)
        self.assertEqual(self.feed.calls, calls)

        cash = self.account("A").cash
        live.start_experiment(self.path, at(8, 1))
        self.assertEqual(self.account("A").cash, cash)
        self.cycle(at(8, 1, 10), 100)                                     # the 16:00 boundary predates Start
        self.assertEqual(self.rows("SELECT * FROM crypto_orders WHERE status = 'pending'"), [])

    def test_pause_cancels_a_pending_buy(self):
        live.start_experiment(self.path, at(-1))
        self.prices(at(), BTC=98)
        self.cycle(at(second=10), 100)
        live.pause_experiment(self.path, at(second=12))
        self.cycle(at(second=20), 100)
        self.assertEqual({r["status"] for r in self.rows("SELECT status FROM crypto_orders")}, {"cancelled"})
        self.assertEqual(self.account("A").cash, 1000)

    def test_ledger_mismatch_stops_buys(self):
        live.start_experiment(self.path, at(-1))
        with live.write(self.path) as db:
            db.execute("UPDATE crypto_accounts SET cash = '999' WHERE id = 'A'")
        self.prices(at(), BTC=98)
        self.cycle(at(second=10), 100)
        self.assertEqual(self.account("A").pending, {})
        self.assertIn("BTC-EUR", self.account("C").pending)
        self.assertEqual(live.snapshot(self.path, self.now)["status"], "attention")


class TodayTests(LiveCase):
    def test_never_started_is_unavailable(self):
        self.assertEqual(today(self.path), {"available": False, "change_eur": None, "realized_eur": "0.00", "trades": []})

    def test_started_today_uses_start_cash(self):
        self.open_position()
        self.cycle(at(1), 110)
        result = today(self.path, at(1))
        self.assertTrue(result["available"])
        qty = self.account("C").positions["BTC-EUR"].qty
        self.assertEqual(result["change_eur"], live.money(self.account("C").cash + qty * 110 - 1000))
        self.assertEqual(result["trades"], [])

    def test_berlin_midnight_mark_and_downtime(self):
        midnight = datetime(2026, 3, 10, 23, tzinfo=timezone.utc)          # 00:00 in Berlin (UTC+1)
        self.assertEqual(live.berlin_midnight(midnight), midnight)
        self.assertEqual(live.berlin_midnight(midnight - timedelta(seconds=1)), midnight - timedelta(days=1))
        live.start_experiment(self.path, at(-1))
        self.prices(at(12), BTC=98)
        self.cycle(at(12, 0, 10), 100)
        self.cycle(at(12, 0, 20), 100)
        self.cycle(midnight + timedelta(seconds=5), 120)
        self.cycle(midnight + timedelta(hours=1, seconds=21), 130)
        self.cycle(midnight + timedelta(hours=1, seconds=31), 130)
        result = today(self.path, self.now)
        qty = D(self.rows("SELECT qty FROM crypto_fills WHERE account = 'C'")[0]["qty"])
        self.assertAlmostEqual(float(result["change_eur"]), float(qty * 10), delta=1)       # 120 -> 130 only
        self.assertGreater(float(result["realized_eur"]), 100)                                # 100 -> 130 realised
        self.assertEqual([t["symbol"] for t in result["trades"]], ["BTC-EUR"])
        # Next day the bot is down at midnight: the last earlier mark counts.
        self.assertEqual(today(self.path, self.now + timedelta(days=1))["change_eur"], "0.00")


if __name__ == "__main__":
    unittest.main()
