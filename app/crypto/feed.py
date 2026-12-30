"""Keyless Coinbase Exchange market data: validated trades and hourly candles.

Only public GET requests are made. Malformed records are dropped, so a bad
candle becomes a visible gap instead of a wrong price.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import httpx

# Also the tie-break order between equal scores.
UNIVERSE = ("BTC-EUR", "ETH-EUR", "SOL-EUR", "XRP-EUR", "DOT-EUR", "ALGO-EUR", "ADA-EUR", "LTC-EUR")

BASE_URL = "https://api.exchange.coinbase.com"
HOUR = timedelta(hours=1)
FOUR_HOURS = timedelta(hours=4)
MAX_CANDLES = 300
TRADES_PAGE = 100
MAX_TRADE_PAGES = 20
MAX_CONCURRENT = 3
ATTEMPTS = 3


class FeedError(RuntimeError):
    pass


@dataclass(frozen=True)
class Trade:
    pair: str
    trade_id: int
    price: Decimal
    size: Decimal
    at: datetime


@dataclass(frozen=True)
class Candle:
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    hours: int = 1


def floor_hour(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def floor_boundary(value: datetime) -> datetime:
    """Start of the four-hour UTC interval containing `value`."""
    return floor_hour(value).replace(hour=value.hour - value.hour % 4)


def _positive(value: object) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError("not a number")
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError("not a positive number")
    return number.normalize()


def parse_trades(pair: str, rows: object) -> list[Trade]:
    """Valid trades, oldest first, each trade_id once."""
    if not isinstance(rows, list):
        raise FeedError(f"{pair}: unexpected trades response.")
    trades: dict[int, Trade] = {}
    for row in rows:
        try:
            at = datetime.fromisoformat(row["time"].replace("Z", "+00:00"))
            if at.tzinfo is None:
                continue
            trade = Trade(pair, int(row["trade_id"]), _positive(row["price"]), _positive(row["size"]), at.astimezone(timezone.utc))
        except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
            continue
        trades[trade.trade_id] = trade
    return [trades[key] for key in sorted(trades)]


def parse_candles(rows: object) -> dict[datetime, Candle]:
    """Valid hourly candles by start; two conflicting versions of an hour cancel out."""
    if not isinstance(rows, list):
        raise FeedError("Unexpected candles response.")
    candles: dict[datetime, Candle] = {}
    conflicts = set()
    for row in rows:
        try:
            stamp, low, high, open_, close, volume = row
            start = datetime.fromtimestamp(int(stamp), timezone.utc)
            candle = Candle(start, _positive(open_), _positive(high), _positive(low), _positive(close), _positive(volume))
        except (TypeError, ValueError, OverflowError, OSError, InvalidOperation):
            continue
        if start != floor_hour(start) or not candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high:
            continue
        if candles.get(start, candle) != candle:
            conflicts.add(start)
        candles[start] = candle
    return {start: candle for start, candle in candles.items() if start not in conflicts}


def aggregate(hourly: dict[datetime, Candle], start: datetime) -> tuple[Candle | None, int]:
    """Four-hour candle starting at `start` and its number of missing hours.

    One missing hour is tolerated (the venue omits hours now and then); with
    two or more missing the candle does not exist.
    """
    parts = [hourly[start + HOUR * i] for i in range(4) if start + HOUR * i in hourly]
    missing = 4 - len(parts)
    if missing > 1:
        return None, missing
    return Candle(start, parts[0].open, max(c.high for c in parts), min(c.low for c in parts), parts[-1].close,
                  sum((c.volume for c in parts), Decimal(0)), len(parts)), missing


def missing_hours(hourly: dict[datetime, Candle], start: datetime, end: datetime) -> list[datetime]:
    count = int((end - start) / HOUR)
    return [start + HOUR * i for i in range(count) if start + HOUR * i not in hourly]


def each_pair(pairs: Iterable[str], call: Callable[[str], object]) -> dict[str, object]:
    """Run `call` per pair with at most three in flight; a FeedError is returned, not raised."""
    def guarded(pair: str) -> object:
        try:
            return call(pair)
        except FeedError as exc:
            return exc
    pairs = list(pairs)
    if not pairs:
        return {}
    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as pool:
        return dict(zip(pairs, pool.map(guarded, pairs)))


class CoinbaseFeed:
    def __init__(self, client: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep):
        self.client = client or httpx.Client(base_url=BASE_URL, timeout=httpx.Timeout(10, connect=5),
                                             headers={"User-Agent": "Guardrail/0.1"})
        self.sleep = sleep
        self.slots = threading.Semaphore(MAX_CONCURRENT)

    def close(self) -> None:
        self.client.close()

    def _get(self, path: str, params: dict) -> object:
        error = "no response"
        for attempt in range(ATTEMPTS):
            if attempt:
                self.sleep(0.5 * 2 ** attempt)
            try:
                with self.slots:
                    response = self.client.get(path, params=params)
            except httpx.HTTPError as exc:
                error = type(exc).__name__
                continue
            if response.status_code == 429 or response.status_code >= 500:
                error = f"HTTP {response.status_code}"
                continue
            if response.status_code != 200:
                raise FeedError(f"Coinbase refused {path} (HTTP {response.status_code}).")
            try:
                return response.json()
            except ValueError:
                error = "invalid JSON"
        raise FeedError(f"Coinbase did not answer {path} after {ATTEMPTS} attempts ({error}).")

    def trades(self, pair: str, since: datetime | None = None) -> tuple[list[Trade], bool]:
        """Recent trades oldest first, and whether they reach back to `since` without a hole."""
        found: dict[int, Trade] = {}
        cursor = None
        for page_number in range(MAX_TRADE_PAGES):
            if page_number:
                self.sleep(0.15)
            params = {"limit": TRADES_PAGE} | ({"after": cursor} if cursor else {})
            raw = self._get(f"/products/{pair}/trades", params)
            page = parse_trades(pair, raw)
            found.update((trade.trade_id, trade) for trade in page)
            ordered = [found[key] for key in sorted(found)]
            if since is None or len(raw) < TRADES_PAGE or (page and page[0].at <= since):
                return ordered, True
            if not page or page[0].trade_id == cursor:
                return ordered, False
            cursor = page[0].trade_id
        return ordered, False

    def hourly(self, pair: str, start: datetime, end: datetime, *, variant: int = 0) -> dict[datetime, Candle]:
        """Hourly candles with start <= candle.start < end.

        Responses are cached by the venue for five minutes per URL, so a
        refetch must pass another `variant` to get a fresh answer.
        """
        result: dict[datetime, Candle] = {}
        cursor = start
        while cursor < end:
            last = min(cursor + HOUR * (MAX_CANDLES - 2), end - HOUR)
            result.update(parse_candles(self._get(f"/products/{pair}/candles", {
                "granularity": 3600, "start": (cursor - timedelta(seconds=variant)).isoformat(), "end": last.isoformat()})))
            cursor = last + HOUR
        return {at: candle for at, candle in result.items() if start <= at < end}

    def hourly_confirmed(self, pair: str, start: datetime, end: datetime) -> dict[datetime, Candle]:
        """Like `hourly`, asking a second time for every stretch with missing hours."""
        candles = self.hourly(pair, start, end)
        gaps = missing_hours(candles, start, end)
        while gaps:
            first = gaps[0]
            until = min(first + HOUR * (MAX_CANDLES - 2), end)
            candles.update({at: c for at, c in self.hourly(pair, first, until, variant=1).items() if at not in candles})
            gaps = [gap for gap in gaps if gap >= until]
        return candles
