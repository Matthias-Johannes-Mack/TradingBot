"""Offline stand-ins for the crypto tests."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from app.crypto import live
from app.crypto.engine import Signal
from app.crypto.feed import HOUR, UNIVERSE, Candle, FeedError, Trade

D = Decimal
T0 = datetime(2026, 3, 10, 8, tzinfo=timezone.utc)


def at(hour=0, minute=0, second=0, day=0):
    """Time relative to T0 (08:00 UTC)."""
    return T0 + timedelta(days=day, hours=hour, minutes=minute, seconds=second)


def candle(start, price, volume=1):
    return Candle(start, D(price), D(price), D(price), D(price), D(volume))


def history(boundary, last, volume=1, bars=21):
    """Prior four-hour closes alternate 99 and 101 (mean 100, deviation 1); the newest closes at `last`."""
    result = {}
    for bar in range(bars):
        start = boundary - 4 * HOUR * (bars - bar)
        newest = bar == bars - 1
        for hour in range(4):
            price = last if newest else (99 if bar % 2 else 101)
            result[start + HOUR * hour] = candle(start + HOUR * hour, price, volume if newest else 1)
    return result


def signal(pair, z, ratio="1", **extra):
    return Signal(pair, D(z), D(ratio), D(ratio) > 1, **extra)


class FakeFeed:
    """Serves hand-made trades and candles, and counts every call."""

    def __init__(self):
        self.trade_rows = {pair: [] for pair in UNIVERSE}
        self.candles = {pair: {} for pair in UNIVERSE}
        self.down = set()
        self.calls = 0
        self.next_id = 0
        self.complete = True

    def close(self):
        pass

    def tick(self, when, price=100, pairs=UNIVERSE):
        for pair in pairs:
            self.next_id += 1
            self.trade_rows[pair].append(Trade(pair, self.next_id, D(price), D(1), when))

    def trades(self, pair, since=None):
        self.calls += 1
        if pair in self.down:
            raise FeedError(f"{pair} is down.")
        return list(self.trade_rows[pair]), self.complete

    def hourly(self, pair, start, end, *, variant=0):
        self.calls += 1
        if pair in self.down:
            raise FeedError(f"{pair} is down.")
        return {when: c for when, c in self.candles[pair].items() if start <= when < end}

    def hourly_confirmed(self, pair, start, end):
        return self.hourly(pair, start, end)


class LiveCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "crypto.sqlite"
        self.feed = FakeFeed()
        self.session = live.Session()
        self.now = at(-1)

    def prices(self, boundary, **last):
        """Neutral history for every coin except those named, e.g. BTC=98."""
        for pair in UNIVERSE:
            self.feed.candles[pair] = history(boundary, last.get(pair[:-4], 100))

    def cycle(self, when, price=None, tick=0):
        """Poll at `when`; with a price, every coin traded `tick` seconds earlier."""
        self.now = when
        if price is not None:
            self.feed.tick(when - timedelta(seconds=tick), price)
        return live.run_cycle(self.path, self.feed, lambda: self.now, self.session)

    def restart(self):
        self.session = live.Session()

    def rows(self, sql, *args):
        with live.connect(self.path) as db:
            return [dict(row) for row in db.execute(sql, args)]

    def account(self, key):
        with live.connect(self.path) as db:
            return live._load(db, key)

    def reasons(self, key):
        return [r["reason"] for r in self.rows("SELECT reason FROM crypto_decisions WHERE account = ? ORDER BY id", key)]

    def open_position(self, **last):
        """Start at 07:00, buy at the 08:00 boundary, fill at 08:00:20."""
        live.start_experiment(self.path, at(-1))
        self.prices(at(), **(last or {"BTC": 98}))
        self.cycle(at(second=10), 100)
        self.cycle(at(second=20), 100)
