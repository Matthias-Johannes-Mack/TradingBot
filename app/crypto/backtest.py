"""Replay of the live rules over hourly Coinbase candles.

The engine is the one the live worker uses. Only the fills are approximated:
the open of the hour that starts at the decision stands in for the first trade.
"""

from __future__ import annotations

import json
import logging
import random
import threading
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from app.crypto.engine import (
    HISTORY, RULES, ZERO, Account, Costs, Decision, Fill, Signal, build_signal, decide, expire_buys, fill_order, submit_exits,
)
from app.crypto.feed import FOUR_HOURS, HOUR, UNIVERSE, Candle, CoinbaseFeed, FeedError, each_pair
from app.crypto.live import connect, init_db, money, utcnow, write

DAY = timedelta(days=1)
LATENCY = timedelta(seconds=1)
DEVELOPMENT_PERCENT = 70
COST_MULTIPLIERS = (0, 1, 2)
BLOCK_DAYS = 7
RESAMPLES = 2000
SEED = 20240101
MIN_DAYS = 30
MIN_TRADES = 10
APPROXIMATION = (
    "Simulated on hourly Coinbase candles, not single trades: each order fills in full at the opening price of the hour that starts at the "
    "decision, with an assumed 1-second delay. Live fills need a real trade within 60 seconds, so quiet coins fill less often live. "
    "Drawdown is measured hourly. Both periods start flat with fresh cash."
)

Hourly = Mapping[str, Mapping[datetime, Candle]]


class Replay:
    """Result of one account over one period."""

    def __init__(self, account: Account):
        self.account = account
        self.decisions: list[Decision] = []
        self.fills: list[Fill] = []
        self.daily: dict[date, Decimal] = {}      # equity at 00:00 UTC
        self.net = ZERO


def score_boundaries(hourly: Hourly, start: datetime, end: datetime) -> dict[datetime, dict[str, Signal]]:
    signals = {}
    boundary = start
    while boundary < end:
        signals[boundary] = {pair: build_signal(pair, hourly.get(pair, {}), boundary) for pair in UNIVERSE}
        boundary += FOUR_HOURS
    return signals


def replay(rule_id: str, hourly: Hourly, signals: Mapping[datetime, Mapping[str, Signal]], start: datetime, end: datetime, costs: Costs) -> Replay:
    """Trade [start, end). A position still open at the end is valued, not sold."""
    account = Account.new(RULES[rule_id])
    run, prices = Replay(account), {}
    pairs = account.rule.pairs

    def settle(at: datetime, hour: datetime) -> None:
        for pair in [p for p in pairs if p in account.pending]:
            candle = hourly[pair].get(hour) if pair in hourly else None
            if candle and at > account.pending[pair].submitted_at:
                prices[pair] = candle.open
                event = fill_order(account, pair, candle.open, at, costs)
                if event.fill:
                    run.fills.append(event.fill)
                    account.mark(account.equity(prices))

    hour = start
    while hour <= end:
        for pair in pairs:
            if (previous := hourly.get(pair, {}).get(hour - HOUR)) is not None:
                prices[pair] = previous.close
        equity = account.equity(prices)
        account.mark(equity)
        if hour.hour == 0:
            run.daily[hour.date()] = equity
        if hour == end:
            break
        expire_buys(account, hour)
        if hour in signals:
            decisions, _ = decide(account, hour, hour, signals[hour], prices, costs)
            run.decisions += decisions
        settle(hour + LATENCY, hour)
        submit_exits(account, hour + LATENCY)
        settle(hour + 2 * LATENCY, hour)
        hour += HOUR
    run.net = account.equity(prices) - account.rule.start
    return run


def valid_days(hourly: Hourly, pairs: tuple[str, ...], start: datetime, end: datetime) -> list[date]:
    """UTC days whose opening and closing prices are both observed for every pair."""
    days, day = [], start
    while day < end:
        if all(hourly.get(p, {}).get(edge - HOUR) for p in pairs for edge in (day, day + DAY)):
            days.append(day.date())
        day += DAY
    return days


def daily_differences(first: Mapping[date, Decimal], second: Mapping[date, Decimal], days: list[date]) -> list[tuple[date, Decimal]]:
    """Daily equity change of `second` minus that of `first`."""
    return [(d, (second[d + DAY] - second[d]) - (first[d + DAY] - first[d])) for d in days]


def bootstrap(differences: list[tuple[date, Decimal]]) -> tuple[Decimal, Decimal] | None:
    """95% interval of the mean from moving 7-day blocks that never span a missing day."""
    values = [value for _, value in differences]
    starts = [i for i in range(len(values) - BLOCK_DAYS + 1) if differences[i + BLOCK_DAYS - 1][0] - differences[i][0] == DAY * (BLOCK_DAYS - 1)]
    if not starts:
        return None
    rng = random.Random(SEED)
    means = []
    for _ in range(RESAMPLES):
        sample: list[Decimal] = []
        while len(sample) < len(values):
            i = rng.choice(starts)
            sample += values[i:i + BLOCK_DAYS]
        means.append(sum(sample[:len(values)], ZERO) / len(values))
    means.sort()
    return means[int(RESAMPLES * 0.025)], means[int(RESAMPLES * 0.975) - 1]


def compare(tested: str, base: Mapping[str, Replay], doubled: Mapping[str, Replay], days: list[date]) -> dict:
    """Tested account minus A on the holdout at normal costs."""
    differences = daily_differences(base["A"].daily, base[tested].daily, days)
    mean = sum((value for _, value in differences), ZERO) / len(differences) if differences else ZERO
    interval = bootstrap(differences)
    trades = {key: base[key].account.closed for key in ("A", tested)}
    few = [f"{key} closed only {count}" for key, count in trades.items() if count < MIN_TRADES]
    if len(days) < MIN_DAYS or interval is None:
        verdict, reason = "inconclusive", f"Only {len(days)} comparable days; at least {MIN_DAYS} are needed."
    elif few:
        verdict, reason = "inconclusive", f"Too few trades: {' and '.join(few)}; at least {MIN_TRADES} each are needed."
    elif interval[0] <= 0 <= interval[1]:
        verdict, reason = "inconclusive", "The likely range includes zero, so the difference may be chance."
    elif interval[1] < 0:
        verdict, reason = "not supported", f"{tested} did worse than A over the whole likely range."
    elif base[tested].net <= 0 or doubled[tested].net <= 0:
        verdict, reason = "not supported", f"{tested} beat A, but did not make money itself at normal and doubled costs."
    else:
        verdict, reason = "supported", f"{tested} beat A over the whole likely range and made money at normal and doubled costs. Past prices only."
    return {"name": f"{tested} minus A", "mean_eur_per_day": money(mean), "low": money(interval[0]) if interval else None,
            "high": money(interval[1]) if interval else None, "matched_days": len(days), "verdict": verdict, "reason": reason}


def evaluate(hourly: Hourly, start: datetime, end: datetime, generated_at: datetime) -> dict:
    """Full report over whole UTC days: 70% development, then 30% untouched holdout."""
    cutoff = start + DAY * ((end - start).days * DEVELOPMENT_PERCENT // 100)
    signals = score_boundaries(hourly, start, end)
    scenarios, holdout = [], {}
    for multiplier in COST_MULTIPLIERS:
        periods = []
        for name, first, last in (("development", start, cutoff), ("holdout", cutoff, end)):
            runs = {key: replay(key, hourly, signals, first, last, Costs().times(multiplier)) for key in RULES}
            if name == "holdout":
                holdout[multiplier] = runs
            periods.append({"name": name, "start": first.isoformat(), "end": last.isoformat(), "accounts": [{
                "id": key, "net_eur": money(run.net), "return_pct": money(run.net / run.account.rule.start * 100),
                "closed_trades": run.account.closed,
                "win_rate_pct": money(Decimal(run.account.wins) / run.account.closed * 100) if run.account.closed else None,
                "max_drawdown_pct": money(run.account.drawdown_pct), "fees_eur": money(run.account.fees),
            } for key, run in runs.items()]})
        scenarios.append({"cost_multiplier": multiplier, "periods": periods})
    days = valid_days(hourly, RULES["A"].pairs, cutoff, end)
    return {"generated_at": generated_at.isoformat(), "start": start.isoformat(), "end": end.isoformat(), "approximation": APPROXIMATION,
            "scenarios": scenarios, "comparisons": [compare(key, holdout[1], holdout[2], days) for key in ("B", "C")]}


def load_history(feed: CoinbaseFeed, days: int, now: datetime) -> tuple[dict, datetime, datetime]:
    end = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - DAY * days
    warm_up = start - FOUR_HOURS * (HISTORY + 1)
    hourly = each_pair(UNIVERSE, lambda pair: feed.hourly_confirmed(pair, warm_up, end))
    for result in hourly.values():
        if isinstance(result, FeedError):
            raise result
    return hourly, start, end


# --- Background job --------------------------------------------------------

_jobs: dict[Path, threading.Thread] = {}
_lock = threading.Lock()


def _store(path: Path, state: str, message: str | None, result: dict | None = None) -> None:
    """Keeps the previous result until a new one replaces it."""
    with write(path) as db:
        db.execute("""INSERT INTO crypto_backtest VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET state = excluded.state,
                      message = excluded.message, result_json = COALESCE(excluded.result_json, result_json)""",
                   (state, message, json.dumps(result) if result else None))


def _run(path: Path, days: int, feed_factory: Callable[[], CoinbaseFeed]) -> None:
    try:
        feed = feed_factory()
        try:
            hourly, start, end = load_history(feed, days, utcnow())
        finally:
            feed.close()
        _store(path, "done", None, evaluate(hourly, start, end, utcnow()))
    except FeedError as exc:
        _store(path, "error", str(exc))
    except Exception:
        logging.exception("Crypto backtest failed")
        _store(path, "error", "The backtest failed. Details are in the server log.")


def start_backtest(path: Path, days: int, feed_factory: Callable[[], CoinbaseFeed] = CoinbaseFeed) -> bool:
    """False when one is already running."""
    path = Path(path).resolve()
    init_db(path)
    with _lock:
        job = _jobs.get(path)
        if job and job.is_alive():
            return False
        _store(path, "running", f"Loading {days} days of hourly prices and replaying them.")
        job = _jobs[path] = threading.Thread(target=_run, args=(path, days, feed_factory), name="crypto-backtest", daemon=True)
        job.start()
    return True


def backtest_status(path: Path) -> dict:
    path = Path(path).resolve()
    init_db(path)
    with _lock:
        job = _jobs.get(path)
        alive = bool(job and job.is_alive())
        with connect(path) as db:
            row = db.execute("SELECT * FROM crypto_backtest WHERE id = 1").fetchone()
        if row and row["state"] == "running" and not alive:
            _store(path, "error", "The last backtest was interrupted. Start it again.")
            with connect(path) as db:
                row = db.execute("SELECT * FROM crypto_backtest WHERE id = 1").fetchone()
    if row is None:
        return {"state": "none", "message": None, "result": None}
    return {"state": row["state"], "message": row["message"], "result": json.loads(row["result_json"]) if row["result_json"] else None}
