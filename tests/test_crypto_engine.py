import unittest
from dataclasses import replace
from datetime import timedelta

from app.crypto.engine import (
    RULES, Account, Costs, LedgerError, Position, build_signal, buy, decide, expire_buys, fill_order, max_drawdown,
    score, sell, submit_exits,
)
from app.crypto.feed import UNIVERSE
from tests.crypto_fakes import D, at, candle, history, signal

COSTS = Costs()
ALL = {pair: D(100) for pair in UNIVERSE}


def neutral(**changes):
    signals = {pair: signal(pair, "0") for pair in UNIVERSE}
    signals.update({f"{key}-EUR": value for key, value in changes.items()})
    return signals


def run(key, signals, account=None, now=None, prices=ALL):
    account = account or Account.new(RULES[key])
    now = now or at()
    decisions, events = decide(account, now, now, signals, prices, COSTS)
    return account, decisions, [event.order.pair for event in events]


class LedgerTests(unittest.TestCase):
    def test_one_unit_round_trip_ends_at_999_70(self):
        account = Account.new(RULES["A"])
        first = buy(account, "BTC-EUR", D(1), D(100), at(), COSTS)
        second = sell(account, "BTC-EUR", D(1), D(100), at(4), COSTS)
        self.assertEqual((first.price, second.price), (D("100.05"), D("99.95")))
        self.assertEqual(account.fees, D("0.20"))
        self.assertEqual(account.cash, D("999.70"))
        self.assertEqual(account.realized, D("-0.30"))
        self.assertEqual(first.cash_change + second.cash_change, account.cash - 1000)
        self.assertFalse(account.positions)

    def test_bad_fills_are_rejected_without_a_trace(self):
        account = Account.new(RULES["A"])
        for qty in (D(0), D(10)):
            with self.assertRaises(LedgerError):
                buy(account, "BTC-EUR", qty, D(100), at(), COSTS)
        with self.assertRaises(LedgerError):
            sell(account, "BTC-EUR", D(1), D(100), at(), COSTS)
        self.assertEqual((account.cash, account.fees, account.entries), (D(1000), D(0), {}))
        buy(account, "BTC-EUR", D(1), D(100), at(), COSTS)
        with self.assertRaises(LedgerError):
            sell(account, "BTC-EUR", D(2), D(100), at(), COSTS)

    def test_quantity_rounds_down_to_eight_decimals(self):
        account, _, _ = run("A", neutral(BTC=signal("BTC-EUR", "-3")))
        event = fill_order(account, "BTC-EUR", D("77777.77"), at(second=1), COSTS)
        self.assertEqual(event.fill.qty, D("0.00128507"))
        self.assertLessEqual(event.fill.qty * event.fill.price, 100)

    def test_drawdown_fixture(self):
        self.assertEqual(max_drawdown([D(1000), D(1050), D(945)]), D(10))


class SignalTests(unittest.TestCase):
    def test_exact_minus_two(self):
        z, ratio, above = score([D(99), D(101)] * 10 + [D(98)], [D(5)] * 21)
        self.assertEqual((z, ratio, above), (D(-2), D(1), False))
        account, _, bought = run("A", neutral(BTC=signal("BTC-EUR", z)))
        self.assertEqual(bought, ["BTC-EUR"])
        self.assertEqual(run("A", neutral(BTC=signal("BTC-EUR", "-1.99999999999")))[2], [])

    def test_only_finished_candles_are_used(self):
        hourly = history(at(), 98)
        before = build_signal("BTC-EUR", hourly, at())
        hourly[at()] = candle(at(), 5)
        self.assertEqual(build_signal("BTC-EUR", hourly, at()), before)
        self.assertEqual(before.z, D(-2))

    def test_gap_rule_tolerates_one_missing_hour(self):
        hourly = history(at(), 98)
        del hourly[at(-20)]
        partial = build_signal("BTC-EUR", hourly, at())
        self.assertTrue(partial.partial)
        self.assertIsNone(partial.problem)
        del hourly[at(-19)]
        gap = build_signal("BTC-EUR", hourly, at())
        self.assertIsNone(gap.z)
        self.assertIn("2 hours", gap.problem)

    def test_zero_variance_is_not_a_score(self):
        flat = {start: replace(c, open=D(7), high=D(7), low=D(7), close=D(7)) for start, c in history(at(), 98).items()}
        result = build_signal("BTC-EUR", flat, at())
        self.assertIsNone(result.z)
        account, _, bought = run("A", neutral(BTC=result, ETH=signal("ETH-EUR", "-2.5")))
        self.assertEqual(bought, ["ETH-EUR"])


class SelectionTests(unittest.TestCase):
    def test_volume_branches(self):
        for ratio, b_buys in (("0.8", []), ("1", []), ("1.2", ["BTC-EUR"])):
            signals = neutral(BTC=signal("BTC-EUR", "-2.3", ratio))
            self.assertEqual(run("A", signals)[2], ["BTC-EUR"])
            self.assertEqual(run("B", signals)[2], b_buys)

    def test_filter_runs_before_ranking(self):
        signals = neutral(BTC=signal("BTC-EUR", "-2.8", "0.8"), ETH=signal("ETH-EUR", "-2.2", "1.2"))
        self.assertEqual(run("A", signals)[2], ["BTC-EUR"])
        self.assertEqual(run("B", signals)[2], ["ETH-EUR"])
        self.assertEqual(run("C", signals)[2], ["BTC-EUR", "ETH-EUR"])

    def test_ties_follow_the_universe_order(self):
        tied = {pair: signal(pair, "-2.5") for pair in reversed(UNIVERSE)}
        self.assertEqual(run("A", tied)[2], ["BTC-EUR"])
        self.assertEqual(run("D", tied)[2], list(UNIVERSE[:4]))

    def test_unrounded_scores_decide(self):
        signals = neutral(BTC=signal("BTC-EUR", "-2.0000000001"), ETH=signal("ETH-EUR", "-2.0000000002"))
        self.assertEqual(run("A", signals)[2], ["ETH-EUR"])

    def test_no_candidate_gives_one_plain_reason(self):
        _, decisions, bought = run("A", neutral(ETH=signal("ETH-EUR", "-1.5")))
        self.assertEqual(bought, [])
        self.assertEqual([d.reason for d in decisions],
                         ["No buy: the lowest coin, ETH, is 1.50 deviations below its 80-hour average; the rule needs 2 below."])

    def test_gap_blocks_only_its_own_pair(self):
        broken = replace(signal("BTC-EUR", "-3"), z=None, problem="2 hours of price history are missing")
        account, decisions, bought = run("D", neutral(BTC=broken, SOL=signal("SOL-EUR", "-1.25")))
        self.assertEqual(bought, ["SOL-EUR"])
        self.assertIn("BTC", decisions[0].reason)
        self.assertEqual(run("A", neutral(BTC=broken, ETH=signal("ETH-EUR", "-2")))[2], ["ETH-EUR"])


class ChallengeTests(unittest.TestCase):
    def test_quarter_size_four_slots_and_no_borrowing(self):
        account, decisions, bought = run("D", {pair: signal(pair, f"-{i + 2}") for i, pair in enumerate(UNIVERSE)})
        self.assertEqual(bought, ["LTC-EUR", "ADA-EUR", "ALGO-EUR", "DOT-EUR"])
        self.assertEqual([o.size_eur for o in account.pending.values()], [D(5), D(5), D(5), D("4.98")])
        for pair in bought:
            self.assertEqual(fill_order(account, pair, D("0.3123"), at(second=1), COSTS).kind, "filled")
        self.assertGreaterEqual(account.cash, 0)
        self.assertEqual(sum(d.action == "skip" for d in decisions), 4)

    def test_compounds_with_marked_equity(self):
        account = Account.new(RULES["D"])
        account.cash = D(30)
        account.positions["BTC-EUR"] = Position("BTC-EUR", D("0.1"), D(50), at(-1), D(5))
        run("D", neutral(ETH=signal("ETH-EUR", "-2")), account)
        self.assertEqual(account.pending["ETH-EUR"].size_eur, D(10))     # (30 + 0.1 * 100) / 4

    def test_minimum_order_is_one_euro(self):
        for cash, expected in ((D("3.99"), []), (D(4), ["ETH-EUR"])):
            account = Account.new(RULES["D"])
            account.cash = cash
            self.assertEqual(run("D", neutral(ETH=signal("ETH-EUR", "-2")), account)[2], expected)

    def test_eight_entries_per_day_and_three_losses(self):
        account = Account.new(RULES["D"])
        account.entries[at().date()] = 7
        self.assertEqual(run("D", {p: signal(p, "-2") for p in UNIVERSE}, account)[2], ["BTC-EUR"])
        self.assertEqual((RULES["D"].loss_limit, RULES["D"].pause), (3, timedelta(hours=24)))


class LimitTests(unittest.TestCase):
    signals = neutral(BTC=signal("BTC-EUR", "-2.5"))

    def test_daily_limit_counts_the_utc_fill_date(self):
        account = Account.new(RULES["A"])
        late = at(15, 59, 30)                                            # 23:59:30 UTC
        run("A", self.signals, account, late)
        fill_order(account, "BTC-EUR", D(100), late + timedelta(seconds=45), COSTS)
        self.assertEqual(account.entries, {(late + timedelta(hours=1)).date(): 1})
        sell(account, "BTC-EUR", account.positions["BTC-EUR"].qty, D(110), at(20), COSTS)
        self.assertEqual(run("A", self.signals, account, at(36))[2], [])   # still the same new UTC day
        self.assertEqual(run("A", self.signals, account, at(40))[2], ["BTC-EUR"])

    def test_two_losses_pause_for_exactly_72_hours(self):
        account = Account.new(RULES["A"])
        for hour in (0, 24):
            buy(account, "BTC-EUR", D(1), D(100), at(hour), COSTS)
            sell(account, "BTC-EUR", D(1), D(100), at(hour + 4), COSTS)
        until = at(28) + timedelta(hours=72)
        self.assertEqual(account.paused_until, until)
        self.assertEqual(run("A", self.signals, account, until - timedelta(microseconds=1))[2], [])
        self.assertEqual(run("A", self.signals, account, until)[2], ["BTC-EUR"])
        self.assertEqual((account.streak, account.paused_until), (0, None))

    def test_break_even_clears_the_streak(self):
        account = Account.new(RULES["A"])
        account.streak = 1
        buy(account, "BTC-EUR", D(1), D(100), at(), COSTS.times(0))
        sell(account, "BTC-EUR", D(1), D(100), at(4), COSTS.times(0))
        self.assertEqual((account.streak, account.wins, account.losses, account.closed), (0, 0, 0, 1))

    def test_exit_ignores_limits_cash_and_pause(self):
        account, _, _ = run("A", self.signals)
        fill_order(account, "BTC-EUR", D(100), at(second=7), COSTS)
        account.cash, account.paused_until = D(0), at(100)
        self.assertEqual(submit_exits(account, at(4, 0, 6)), [])
        self.assertEqual(len(submit_exits(account, at(4, 0, 7))), 1)
        self.assertEqual(submit_exits(account, at(4, 0, 8)), [])
        self.assertEqual(fill_order(account, "BTC-EUR", D(90), at(4, 0, 9), COSTS).kind, "filled")
        self.assertGreater(account.cash, 0)

    def test_position_blocks_the_boundary_it_was_held_over(self):
        account, _, _ = run("A", self.signals, now=at(12))
        fill_order(account, "BTC-EUR", D(100), at(12, 0, 5), COSTS)
        self.assertEqual(run("A", self.signals, account, at(16))[2], [])
        submit_exits(account, at(16, 0, 5))
        fill_order(account, "BTC-EUR", D(110), at(16, 0, 6), COSTS)
        decisions, events = decide(account, at(16), at(16, 1), self.signals, ALL, COSTS)
        self.assertEqual(events, [])

    def test_buy_expiry_frees_the_slot(self):
        account, _, _ = run("A", self.signals)
        self.assertEqual(expire_buys(account, at(second=59)), [])
        self.assertEqual([e.kind for e in expire_buys(account, at(second=60))], ["expired"])
        self.assertEqual((account.pending, account.entries, account.cash), ({}, {}, D(1000)))

    def test_pause_that_starts_before_the_fill_refuses_the_buy(self):
        account, _, _ = run("C", self.signals)
        account.paused_until = at(5)
        event = fill_order(account, "BTC-EUR", D(100), at(second=5), COSTS)
        self.assertEqual((event.kind, account.cash), ("rejected", D(1000)))


if __name__ == "__main__":
    unittest.main()
