"""Persistent forward simulation: SQLite state plus one polling worker.

Every network call happens before a write transaction opens. Each fill is
committed together with cash, position, daily count and loss streak, so a crash
leaves either the whole trade or none of it.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from app.crypto.engine import (
    HISTORY, HOLD, RULES, ZERO, Account, Costs, Decision, Event, Order, Position, Signal,
    build_signal, cancel_buys, coin, decide, eligible, expire_buys, fill_order, places, submit_exits,
)
from app.crypto.feed import (
    FOUR_HOURS, HOUR, UNIVERSE, Candle, CoinbaseFeed, FeedError, each_pair, floor_boundary, floor_hour, missing_hours,
)

BERLIN = ZoneInfo("Europe/Berlin")
COSTS = Costs()
IDLE_SECONDS = 5          # database check only, no network
POLL_SECONDS = 30
PENDING_SECONDS = 10
SETTLE = timedelta(seconds=10)            # let the venue publish the hour that just closed
CONFIRM = timedelta(seconds=90)           # how long a missing newest hour may still appear
GRACE = timedelta(minutes=5)              # later than this a boundary is missed, never traded
STALE = timedelta(seconds=60)
DISPLAY_STALE = timedelta(seconds=120)
QUIET = timedelta(hours=1)                # a pair without any trade for this long is not tradable
OVERDUE = timedelta(minutes=5)
DAY_MARK_WINDOW = timedelta(minutes=10)
MAX_SERIES = 200
MAX_DECISIONS = 40


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def money(value: Decimal) -> str:
    text = f"{value:.2f}"
    return "0.00" if text == "-0.00" else text


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def write(path: Path) -> Iterator[sqlite3.Connection]:
    """One all-or-nothing write transaction, serialised against other writers."""
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        yield db


SCHEMA = (
    "CREATE TABLE IF NOT EXISTS crypto_meta (key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE IF NOT EXISTS crypto_accounts (
        id TEXT PRIMARY KEY, started_at TEXT, last_boundary TEXT, cash TEXT NOT NULL,
        entries_json TEXT NOT NULL DEFAULT '{}', last_exit_json TEXT NOT NULL DEFAULT '{}',
        streak INTEGER NOT NULL DEFAULT 0, paused_until TEXT, closed INTEGER NOT NULL DEFAULT 0,
        wins INTEGER NOT NULL DEFAULT 0, losses INTEGER NOT NULL DEFAULT 0, fees TEXT NOT NULL DEFAULT '0',
        realized TEXT NOT NULL DEFAULT '0', peak TEXT NOT NULL, drawdown_pct TEXT NOT NULL DEFAULT '0'
    )""",
    """CREATE TABLE IF NOT EXISTS crypto_positions (
        account TEXT NOT NULL, pair TEXT NOT NULL, qty TEXT NOT NULL, entry_price TEXT NOT NULL,
        entry_at TEXT NOT NULL, cost TEXT NOT NULL, PRIMARY KEY (account, pair)
    )""",
    """CREATE TABLE IF NOT EXISTS crypto_orders (
        id TEXT PRIMARY KEY, account TEXT NOT NULL, pair TEXT NOT NULL, side TEXT NOT NULL,
        submitted_at TEXT NOT NULL, size_eur TEXT NOT NULL, why TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', resolved_at TEXT, reason TEXT
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS crypto_orders_open ON crypto_orders(account, pair) WHERE status = 'pending'",
    """CREATE TABLE IF NOT EXISTS crypto_fills (
        order_id TEXT PRIMARY KEY, account TEXT NOT NULL, pair TEXT NOT NULL, side TEXT NOT NULL,
        trade_id INTEGER NOT NULL, at TEXT NOT NULL, observed_at TEXT NOT NULL, reference TEXT NOT NULL,
        price TEXT NOT NULL, qty TEXT NOT NULL, fee TEXT NOT NULL, slippage TEXT NOT NULL,
        cash_change TEXT NOT NULL, cash_after TEXT NOT NULL, net TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS crypto_fills_account ON crypto_fills(account, at)",
    """CREATE TABLE IF NOT EXISTS crypto_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, account TEXT NOT NULL, pair TEXT,
        action TEXT NOT NULL, reason TEXT NOT NULL, boundary TEXT, detail_json TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS crypto_marks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, at TEXT NOT NULL,
        kind TEXT NOT NULL, equity TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS crypto_marks_account ON crypto_marks(account, at)",
    """CREATE TABLE IF NOT EXISTS crypto_markets (
        pair TEXT PRIMARY KEY, price TEXT, price_at TEXT, heartbeat_at TEXT, zscore TEXT,
        volume_ratio TEXT, candle_end TEXT, problem TEXT, partial INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS crypto_backtest (
        id INTEGER PRIMARY KEY CHECK (id = 1), state TEXT NOT NULL, message TEXT, result_json TEXT
    )""",
)


def init_db(path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as db:
        for statement in SCHEMA:
            db.execute(statement)
        known = {row["id"] for row in db.execute("SELECT id FROM crypto_accounts")}
        for rule in RULES.values():
            if rule.id not in known:
                db.execute("INSERT OR IGNORE INTO crypto_accounts (id, cash, peak) VALUES (?, ?, ?)",
                           (rule.id, str(rule.start), str(rule.start)))


# --- State <-> rows --------------------------------------------------------

def _meta(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute("SELECT value FROM crypto_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _set_meta(db: sqlite3.Connection, key: str, value: str | None) -> None:
    db.execute("INSERT INTO crypto_meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def _load(db: sqlite3.Connection, account_id: str) -> Account:
    row = db.execute("SELECT * FROM crypto_accounts WHERE id = ?", (account_id,)).fetchone()
    positions = {p["pair"]: Position(p["pair"], Decimal(p["qty"]), Decimal(p["entry_price"]), _time(p["entry_at"]), Decimal(p["cost"]))
                 for p in db.execute("SELECT * FROM crypto_positions WHERE account = ? ORDER BY entry_at, pair", (account_id,))}
    pending = {o["pair"]: Order(o["id"], o["pair"], o["side"], _time(o["submitted_at"]), Decimal(o["size_eur"]), o["why"])
               for o in db.execute("SELECT * FROM crypto_orders WHERE account = ? AND status = 'pending' ORDER BY submitted_at, pair", (account_id,))}
    return Account(
        RULES[account_id], Decimal(row["cash"]), positions, pending,
        {date.fromisoformat(d): n for d, n in json.loads(row["entries_json"]).items()},
        {p: _time(at) for p, at in json.loads(row["last_exit_json"]).items()},
        row["streak"], _time(row["paused_until"]), row["closed"], row["wins"], row["losses"],
        Decimal(row["fees"]), Decimal(row["realized"]), Decimal(row["peak"]), Decimal(row["drawdown_pct"]),
    )


def _save(db: sqlite3.Connection, account: Account) -> None:
    """Orders and fills are written by `_record`; everything else is stored here."""
    key = account.rule.id
    db.execute("""UPDATE crypto_accounts SET cash = ?, entries_json = ?, last_exit_json = ?, streak = ?, paused_until = ?,
                  closed = ?, wins = ?, losses = ?, fees = ?, realized = ?, peak = ?, drawdown_pct = ? WHERE id = ?""",
               (str(account.cash), json.dumps({d.isoformat(): n for d, n in account.entries.items()}),
                json.dumps({p: at.isoformat() for p, at in account.last_exit.items()}), account.streak, _iso(account.paused_until),
                account.closed, account.wins, account.losses, str(account.fees), str(account.realized), str(account.peak),
                str(account.drawdown_pct), key))
    db.execute("DELETE FROM crypto_positions WHERE account = ?", (key,))
    db.executemany("INSERT INTO crypto_positions VALUES (?, ?, ?, ?, ?, ?)",
                   [(key, p.pair, str(p.qty), str(p.entry_price), p.entry_at.isoformat(), str(p.cost)) for p in account.positions.values()])


def _journal(db: sqlite3.Connection, account_id: str, decision: Decision, boundary: datetime | None = None, detail: object = None) -> None:
    db.execute("INSERT INTO crypto_decisions (at, account, pair, action, reason, boundary, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
               (decision.at.isoformat(), account_id, decision.pair, decision.action, decision.reason, _iso(boundary),
                json.dumps(detail) if detail is not None else None))


def _record(db: sqlite3.Connection, account: Account, event: Event, trade_id: int = 0, observed_at: datetime | None = None) -> None:
    order, key = event.order, account.rule.id
    if event.kind == "submitted":
        db.execute("INSERT INTO crypto_orders (id, account, pair, side, submitted_at, size_eur, why) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (order.id, key, order.pair, order.side, order.submitted_at.isoformat(), str(order.size_eur), order.why))
        return
    changed = db.execute("UPDATE crypto_orders SET status = ?, resolved_at = ?, reason = ? WHERE id = ? AND status = 'pending'",
                         (event.kind, event.at.isoformat(), event.reason, order.id)).rowcount
    if changed != 1:
        raise RuntimeError(f"Order {order.id} was already resolved")
    if event.fill is None:
        if event.reason:
            _journal(db, key, Decision(event.at, order.pair, "skip", event.reason))
        return
    f = event.fill
    db.execute("INSERT INTO crypto_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (order.id, key, f.pair, f.side, trade_id, f.at.isoformat(), observed_at.isoformat(), str(f.reference), str(f.price),
                str(f.qty), str(f.fee), str(f.slippage), str(f.cash_change), str(account.cash), None if f.net is None else str(f.net)))
    _journal(db, key, Decision(f.at, f.pair, f.side, event.reason))
    if f.side == "sell" and account.paused_until == f.at + account.rule.pause:
        _journal(db, key, Decision(f.at, None, "pause", f"{account.rule.loss_limit} losses in a row: no new buys until "
                                                        f"{account.paused_until:%d %b %H:%M} UTC."))


def _mark(db: sqlite3.Connection, account: Account, prices: Mapping[str, Decimal], now: datetime, kind: str) -> None:
    equity = account.equity(prices)
    account.mark(equity)
    db.execute("INSERT INTO crypto_marks (account, at, kind, equity) VALUES (?, ?, ?, ?)", (account.rule.id, now.isoformat(), kind, str(equity)))


def _markets(db: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {row["pair"]: row for row in db.execute("SELECT * FROM crypto_markets")}


def _prices(markets: Mapping[str, sqlite3.Row]) -> dict[str, Decimal]:
    return {pair: Decimal(row["price"]) for pair, row in markets.items() if row["price"]}


def ledger_problem(db: sqlite3.Connection, account: Account) -> str | None:
    """Rebuild cash and holdings from the fills; any difference stops new buys."""
    cash, held = account.rule.start, {}
    for row in db.execute("SELECT pair, side, qty, cash_change FROM crypto_fills WHERE account = ?", (account.rule.id,)):
        cash += Decimal(row["cash_change"])
        held[row["pair"]] = held.get(row["pair"], ZERO) + Decimal(row["qty"]) * (1 if row["side"] == "buy" else -1)
    # The tolerance only absorbs decimal rounding far below a cent.
    if abs(cash - account.cash) > Decimal("1e-9") or {p: q for p, q in held.items() if q} != {p: x.qty for p, x in account.positions.items()}:
        return f"Account {account.rule.id} does not match its trade list, so it buys nothing until this is reviewed."
    return None


# --- Operator controls -----------------------------------------------------

def start_experiment(path: Path, now: datetime | None = None) -> None:
    """Switch new entries on. Cash, positions and history are never reset."""
    init_db(path)
    with write(path) as db:
        if _meta(db, "enabled") == "1":
            return
        now = now or utcnow()
        _set_meta(db, "enabled", "1")
        _set_meta(db, "enabled_at", now.isoformat())
        for key in RULES:
            # Only boundaries after this moment are traded.
            db.execute("UPDATE crypto_accounts SET last_boundary = ? WHERE id = ?", (floor_boundary(now).isoformat(), key))
            if db.execute("SELECT started_at FROM crypto_accounts WHERE id = ?", (key,)).fetchone()["started_at"] is None:
                db.execute("UPDATE crypto_accounts SET started_at = ? WHERE id = ?", (now.isoformat(), key))
                account = _load(db, key)
                _mark(db, account, {}, now, "start")
                _save(db, account)


def pause_experiment(path: Path, now: datetime | None = None) -> None:
    """Cancel pending buys and block new ones. Scheduled exits keep running."""
    init_db(path)
    with write(path) as db:
        if _meta(db, "enabled") != "1":
            return
        now = now or utcnow()
        _set_meta(db, "enabled", "0")
        for key in RULES:
            account = _load(db, key)
            events = cancel_buys(account, now, "")
            for event in events:
                _record(db, account, event)
            _save(db, account)
            cancelled = f" Cancelled the open buy of {', '.join(coin(e.order.pair) for e in events)}." if events else ""
            _journal(db, key, Decision(now, None, "pause", f"Paused by you: no new buys, open positions still sell on time.{cancelled}"))


# --- Worker cycle ----------------------------------------------------------

@dataclass
class Session:
    """What the worker remembers between polls; safe to lose on restart."""
    polled_at: dict[str, datetime] = field(default_factory=dict)
    boundary: datetime | None = None
    candles: dict[str, dict[datetime, Candle]] = field(default_factory=dict)
    attempts: dict[str, int] = field(default_factory=dict)
    display_at: datetime | None = None


def run_cycle(path: Path, feed: CoinbaseFeed, clock: Callable[[], datetime] = utcnow, session: Session | None = None) -> float:
    """One poll. Returns the seconds to wait before the next one."""
    session = session if session is not None else Session()
    now = clock()
    with connect(path) as db:
        enabled = _meta(db, "enabled") == "1"
        orders = db.execute("SELECT pair, submitted_at FROM crypto_orders WHERE status = 'pending'").fetchall()
        held = {row["pair"] for row in db.execute("SELECT DISTINCT pair FROM crypto_positions")}
    if not enabled and not orders and not held:
        return IDLE_SECONDS

    since: dict[str, datetime] = {}
    for order in orders:
        # Older trades can never fill, so there is no need to page past them.
        start = max(_time(order["submitted_at"]), now - STALE)
        since[order["pair"]] = min(start, since.get(order["pair"], start))
    wanted = set(UNIVERSE) if enabled else held | set(since)
    due = [p for p in UNIVERSE if p in wanted and (
        p in since or p not in session.polled_at or now - session.polled_at[p] >= timedelta(seconds=POLL_SECONDS - 5))]

    def poll(pair: str) -> tuple:
        trades, complete = feed.trades(pair, since.get(pair))
        return trades, complete, clock()

    polled = each_pair(due, poll)
    session.polled_at.update({pair: now for pair in due})
    _settle(path, polled, clock)
    deciding = _boundary(path, feed, clock, session) if enabled else False
    return _next_wait(path, clock(), deciding)


def _settle(path: Path, polled: Mapping[str, object], clock: Callable[[], datetime]) -> None:
    """Apply observed trades: fills first, then expiries, due exits and equity marks."""
    errors = [str(result) for result in polled.values() if isinstance(result, FeedError)]
    good = {pair: result for pair, result in polled.items() if not isinstance(result, FeedError)}
    with write(path) as db:
        now = clock()
        for pair, (trades, _, observed_at) in good.items():
            db.execute("INSERT OR IGNORE INTO crypto_markets (pair) VALUES (?)", (pair,))
            db.execute("UPDATE crypto_markets SET heartbeat_at = ? WHERE pair = ?", (observed_at.isoformat(), pair))
            if trades:
                db.execute("UPDATE crypto_markets SET price = ?, price_at = ? WHERE pair = ? AND (price_at IS NULL OR price_at <= ?)",
                           (str(trades[-1].price), trades[-1].at.isoformat(), pair, trades[-1].at.isoformat()))
        if polled:
            _set_meta(db, "last_error", " ".join(errors) or None)
        _set_meta(db, "last_checked_at", now.isoformat())
        markets = _markets(db)
        prices = _prices(markets)
        seen = [at for row in markets.values() if (at := _time(row["price_at"]))]
        # If this computer's clock runs behind the venue, never submit "before" a trade already seen.
        submit_at = max([now, *seen])
        day_start = berlin_midnight(now)
        for key in RULES:
            account = _load(db, key)
            fills = []
            for order in account.pending.values():
                trades, complete, observed_at = good.get(order.pair, ((), False, now))
                match = next((t for t in trades if eligible(order, t.at, observed_at)), None) if complete else None
                if match:
                    fills.append((match.at, UNIVERSE.index(order.pair), match, observed_at))
            fills.sort(key=lambda item: item[:2])
            fresh = all(pair in markets and _fresh(markets[pair], now) for pair in account.positions)
            last = db.execute("SELECT MAX(at) AS at, MAX(CASE WHEN kind = 'day' THEN at END) AS day FROM crypto_marks WHERE account = ?", (key,)).fetchone()
            if last["at"] is None:
                continue        # never started
            day_open = fresh and _time(last["at"]) < day_start and (last["day"] is None or _time(last["day"]) < day_start)
            marked = False
            for at, _, trade, observed_at in fills:
                if day_open and at >= day_start:
                    _mark(db, account, prices, now, "day")
                    day_open, marked = False, True
                event = fill_order(account, trade.pair, trade.price, at, COSTS)
                _record(db, account, event, trade.trade_id, observed_at)
                if event.fill:
                    _mark(db, account, prices, now, "fill")
                    marked = True
            if day_open:
                _mark(db, account, prices, now, "day")
                marked = True
            for event in expire_buys(account, now) + submit_exits(account, submit_at):
                _record(db, account, event)
            if fresh and not marked and _time(last["at"]) < floor_hour(now):
                _mark(db, account, prices, now, "hour")
            _save(db, account)


def _fresh(market: sqlite3.Row, now: datetime) -> bool:
    heartbeat, price_at = _time(market["heartbeat_at"]), _time(market["price_at"])
    return bool(heartbeat and price_at and now - heartbeat <= STALE and now - price_at <= QUIET)


def _boundary(path: Path, feed: CoinbaseFeed, clock: Callable[[], datetime], session: Session) -> bool:
    """Evaluate the newest four-hour boundary. True while a decision is still outstanding."""
    now = clock()
    boundary = floor_boundary(now)
    with connect(path) as db:
        waiting = [row["id"] for row in db.execute("SELECT id, last_boundary FROM crypto_accounts") if _time(row["last_boundary"]) < boundary]
        markets = _markets(db)
    if waiting and now > boundary + GRACE:
        _log_missed(path, waiting, boundary, now)
        waiting = []
    if now < boundary + SETTLE:
        return bool(waiting)
    if session.boundary != boundary:
        session.boundary, session.candles, session.attempts, session.display_at = boundary, {}, {}, None
    unscored = [p for p in UNIVERSE if p not in markets or _time(markets[p]["candle_end"]) != boundary]
    if not waiting:
        # Nothing to trade, but keep the displayed scores current (for example right after Start).
        if not unscored or (session.display_at and now - session.display_at < timedelta(minutes=1)):
            return False
        session.display_at = now

    start = boundary - FOUR_HOURS * (HISTORY + 1)

    def load(pair: str) -> dict[datetime, Candle]:
        return feed.hourly(pair, start, boundary, variant=session.attempts.get(pair, 0))

    needed = [p for p in unscored if session.attempts.get(p, 0) < 2 or missing_hours(session.candles.get(p, {}), boundary - FOUR_HOURS, boundary)]
    loaded = each_pair(needed, load)
    now = clock()
    late = now >= boundary + CONFIRM
    ready = {}
    for pair in unscored:
        if pair in loaded:
            session.attempts[pair] = session.attempts.get(pair, 0) + 1
            if not isinstance(loaded[pair], FeedError):
                session.candles[pair] = {**session.candles.get(pair, {}), **loaded[pair]}
        hourly = session.candles.get(pair)
        confirmed = session.attempts.get(pair, 0) >= 2
        if hourly is None:
            if late and confirmed:
                ready[pair] = Signal(pair, candle_end=boundary, problem="price history could not be loaded")
        elif not missing_hours(hourly, start, boundary) or confirmed and (
                late or not missing_hours(hourly, boundary - FOUR_HOURS, boundary)):
            ready[pair] = build_signal(pair, hourly, boundary)

    with write(path) as db:
        for signal in ready.values():
            db.execute("INSERT OR IGNORE INTO crypto_markets (pair) VALUES (?)", (signal.pair,))
            if signal.problem == "price history could not be loaded" and not waiting:
                continue        # try again later, for display only
            db.execute("UPDATE crypto_markets SET zscore = ?, volume_ratio = ?, candle_end = ?, problem = ?, partial = ? WHERE pair = ?",
                       (None if signal.z is None else str(signal.z), None if signal.volume_ratio is None else str(signal.volume_ratio),
                        boundary.isoformat(), signal.problem, int(signal.partial), signal.pair))
        if _meta(db, "enabled") != "1":
            return False
        markets, now = _markets(db), clock()
        remaining = False
        for key in waiting:
            account = _load(db, key)
            if _time(db.execute("SELECT last_boundary FROM crypto_accounts WHERE id = ?", (key,)).fetchone()[0]) >= boundary:
                continue
            signals = {p: _stored_signal(markets.get(p), p, boundary, now) for p in account.rule.pairs}
            incomplete = any(s is None or s.problem == "live prices are stale" for s in signals.values())
            if incomplete and not late or now > boundary + GRACE:
                remaining = True        # retried in the next cycle, or logged as missed there
                continue
            signals = {p: s or Signal(p, problem="price history could not be loaded") for p, s in signals.items()}
            problem = ledger_problem(db, account)
            if problem:
                decisions, events = [Decision(now, None, "skip", problem)], []
            else:
                seen = [at for p in account.rule.pairs if p in markets and (at := _time(markets[p]["price_at"]))]
                decisions, events = decide(account, boundary, max([now, *seen]), signals, _prices(markets), COSTS)
            detail = {p: {"z": None if s.z is None else str(s.z), "volume_ratio": None if s.volume_ratio is None else str(s.volume_ratio),
                          "problem": s.problem, "partial": s.partial} for p, s in signals.items()}
            for event in events:
                _record(db, account, event)
            for decision in decisions:
                _journal(db, key, decision, boundary, detail)
            _save(db, account)
            db.execute("UPDATE crypto_accounts SET last_boundary = ? WHERE id = ?", (boundary.isoformat(), key))
        return remaining


def _stored_signal(row: sqlite3.Row | None, pair: str, boundary: datetime, now: datetime) -> Signal | None:
    if row is None or _time(row["candle_end"]) != boundary:
        return None
    problem = row["problem"]
    if problem is None and (row["heartbeat_at"] is None or now - _time(row["heartbeat_at"]) > STALE):
        problem = "live prices are stale"
    elif problem is None and not _fresh(row, now):
        problem = "nobody traded it in the last hour"
    ratio = Decimal(row["volume_ratio"]) if row["volume_ratio"] else None
    return Signal(pair, Decimal(row["zscore"]) if row["zscore"] else None, ratio, ratio is not None and ratio > 1, boundary, problem, bool(row["partial"]))


def _log_missed(path: Path, accounts: list[str], boundary: datetime, now: datetime) -> None:
    with write(path) as db:
        for key in accounts:
            last = _time(db.execute("SELECT last_boundary FROM crypto_accounts WHERE id = ?", (key,)).fetchone()[0])
            if last >= boundary:
                continue
            count = int((boundary - last) / FOUR_HOURS)
            _journal(db, key, Decision(now, None, "skip", f"Missed {count} decision time{'s' if count > 1 else ''} up to {boundary:%d %b %H:%M} UTC "
                                                          "because the bot was not running or had no data. Nothing is traded late."), boundary)
            db.execute("UPDATE crypto_accounts SET last_boundary = ? WHERE id = ?", (boundary.isoformat(), key))


def _next_wait(path: Path, now: datetime, deciding: bool) -> float:
    with connect(path) as db:
        if deciding or db.execute("SELECT 1 FROM crypto_orders WHERE status = 'pending'").fetchone():
            return PENDING_SECONDS
        events = [_time(row["entry_at"]) + HOLD for row in db.execute("SELECT entry_at FROM crypto_positions")]
        events.append(floor_boundary(now) + FOUR_HOURS + SETTLE)
    return min(POLL_SECONDS, max(1.0, (min(events) - now).total_seconds()))


class CryptoWorker:
    def __init__(self, path: Path, feed: CoinbaseFeed | None = None):
        self.path = Path(path)
        self.feed = feed
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        init_db(self.path)
        self.thread = threading.Thread(target=self._loop, name="crypto-simulation", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _loop(self) -> None:
        feed = self.feed or CoinbaseFeed(sleep=self.stop_event.wait)
        session = Session()
        while not self.stop_event.is_set():
            try:
                wait = run_cycle(self.path, feed, session=session)
            except Exception:
                logging.exception("Crypto simulation check failed; will retry")
                wait = POLL_SECONDS
            self.stop_event.wait(wait)
        if self.feed is None:
            feed.close()


# --- Views -----------------------------------------------------------------

def berlin_midnight(now: datetime) -> datetime:
    day = now.astimezone(BERLIN).date()
    return datetime(day.year, day.month, day.day, tzinfo=BERLIN).astimezone(timezone.utc)


def _opening(db: sqlite3.Connection, account_id: str, day_start: datetime) -> Decimal | None:
    """Equity at the start of the Berlin day, or None when the account never started."""
    row = db.execute("SELECT equity FROM crypto_marks WHERE account = ? AND kind = 'day' AND at >= ? AND at <= ? ORDER BY at, id LIMIT 1",
                     (account_id, day_start.isoformat(), (day_start + DAY_MARK_WINDOW).isoformat())).fetchone()
    # The bot was down at midnight: the last earlier mark. Started today: its start cash.
    row = row or db.execute("SELECT equity FROM crypto_marks WHERE account = ? AND at < ? ORDER BY at DESC, id DESC LIMIT 1",
                            (account_id, day_start.isoformat())).fetchone()
    row = row or db.execute("SELECT equity FROM crypto_marks WHERE account = ? AND kind = 'start'", (account_id,)).fetchone()
    return Decimal(row["equity"]) if row else None


def _sales_today(db: sqlite3.Connection, account_id: str, day_start: datetime) -> list[sqlite3.Row]:
    return db.execute("SELECT at, pair, net FROM crypto_fills WHERE account = ? AND side = 'sell' AND at >= ? ORDER BY at DESC",
                      (account_id, day_start.isoformat())).fetchall()


def today(path: Path, now: datetime | None = None) -> dict:
    """Account C since midnight in Berlin, for the shared daily total."""
    init_db(path)
    day_start = berlin_midnight(now or utcnow())
    with connect(path) as db:
        opening = _opening(db, "C", day_start)
        sales = _sales_today(db, "C", day_start)
        change = None if opening is None else _load(db, "C").equity(_prices(_markets(db))) - opening
    return {
        "available": change is not None,
        "change_eur": None if change is None else money(change),
        "realized_eur": money(sum((Decimal(s["net"]) for s in sales), ZERO)),
        "trades": [{"at": s["at"], "symbol": s["pair"], "net_eur": money(Decimal(s["net"]))} for s in sales],
    }


def _plain(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _account_view(db: sqlite3.Connection, account: Account, prices: Mapping[str, Decimal], now: datetime) -> dict:
    rule, equity, day_start = account.rule, account.equity(prices), berlin_midnight(now)
    opening = _opening(db, rule.id, day_start)
    marks = [{"at": r["at"], "equity_eur": money(Decimal(r["equity"]))}
             for r in db.execute("SELECT at, equity FROM crypto_marks WHERE account = ? ORDER BY at, id", (rule.id,))]
    if len(marks) >= MAX_SERIES:
        step = (len(marks) - 1) / (MAX_SERIES - 2)
        marks = [marks[round(i * step)] for i in range(MAX_SERIES - 1)]
    if marks:
        marks.append({"at": now.isoformat(), "equity_eur": money(equity)})
    paused = account.paused_until if account.paused_until and account.paused_until > now else None
    view = {
        "id": rule.id, "name": rule.name, "role": rule.role, "rule": rule.text,
        "start_eur": money(rule.start), "cash_eur": money(account.cash), "equity_eur": money(equity),
        "total_pnl_eur": money(equity - rule.start), "return_pct": money((equity / rule.start - 1) * 100),
        "today_pnl_eur": None if opening is None else money(equity - opening),
        "today_realized_eur": money(sum((Decimal(s["net"]) for s in _sales_today(db, rule.id, day_start)), ZERO)),
        "closed_trades": account.closed, "wins": account.wins, "losses": account.losses,
        "win_rate_pct": money(Decimal(account.wins) / account.closed * 100) if account.closed else None,
        "max_drawdown_pct": money(account.drawdown_pct), "fees_eur": money(account.fees), "paused_until": _iso(paused),
        "positions": [{
            "pair": p.pair, "qty": _plain(p.qty), "entry_price": f"{p.entry_price:.{places(p.entry_price)}f}",
            "entry_at": p.entry_at.isoformat(), "exit_due_at": p.exit_due_at.isoformat(),
            "value_eur": money(value := p.qty * prices.get(p.pair, p.entry_price)), "unrealized_eur": money(value - p.cost),
        } for p in account.positions.values()],
        "pending": [{"pair": o.pair, "side": o.side, "submitted_at": o.submitted_at.isoformat()} for o in account.pending.values()],
        "series": marks,
    }
    if rule.target:
        view["goal"] = {"target_eur": money(rule.target), "progress_pct": f"{equity / rule.target * 100:.4f}",
                        "multiple_needed": f"{rule.target / equity:.1f}" if equity > 0 else "0.0"}
    return view


def _market_view(row: sqlite3.Row | None, pair: str, active: bool, starting: bool, now: datetime) -> dict:
    row = row or {key: None for key in ("price", "price_at", "heartbeat_at", "zscore", "volume_ratio", "candle_end", "problem", "partial")}
    heartbeat = _time(row["heartbeat_at"])
    stale = active and not starting and (heartbeat is None or now - heartbeat > DISPLAY_STALE)
    notes = []
    if not active:
        notes.append("Not updated while the experiment is off.")
    elif stale:
        notes.append("No fresh price from Coinbase.")
    if row["problem"]:
        notes.append(f"Skipped: {row['problem']}.")
    if row["partial"]:
        notes.append("Partial: one hour is missing in a 4-hour candle.")
    return {
        "pair": pair, "accounts": [r.id for r in RULES.values() if pair in r.pairs],
        "price": _plain(Decimal(row["price"])) if row["price"] else None, "price_at": row["price_at"],
        "zscore": round(float(row["zscore"]), 4) if row["zscore"] else None,
        "volume_ratio": round(float(row["volume_ratio"]), 4) if row["volume_ratio"] else None,
        "candle_end": row["candle_end"], "stale": stale, "note": " ".join(notes) or None,
    }


def snapshot(path: Path, now: datetime | None = None) -> dict:
    init_db(path)
    now = now or utcnow()
    with connect(path) as db:
        enabled = _meta(db, "enabled") == "1"
        checked, enabled_at, error = _time(_meta(db, "last_checked_at")), _time(_meta(db, "enabled_at")), _meta(db, "last_error")
        accounts = [_load(db, key) for key in RULES]
        problems = [problem for account in accounts if (problem := ledger_problem(db, account))]
        markets, evaluated = _markets(db), _time(db.execute("SELECT MIN(last_boundary) FROM crypto_accounts").fetchone()[0])
        held = {pair for account in accounts for pair in [*account.positions, *account.pending]}
        starting = enabled and now - enabled_at < DISPLAY_STALE
        prices = _prices(markets)
        views = [_market_view(markets.get(p), p, enabled or p in held, starting, now) for p in UNIVERSE]
        decisions = [dict(row) for row in db.execute("SELECT at, account, pair, action, reason FROM crypto_decisions ORDER BY id DESC LIMIT ?", (MAX_DECISIONS,))]
        account_views = [_account_view(db, account, prices, now) for account in accounts]
    overdue = sorted({coin(p.pair) for a in accounts for p in a.positions.values() if now - p.exit_due_at > OVERDUE})
    if overdue:
        problems.append(f"The sale of {', '.join(overdue)} is overdue and waits for the next fresh trade.")
    stale = [coin(view["pair"]) for view in views if view["stale"]]
    silent = (enabled or held) and not starting and (checked is None or now - checked > DISPLAY_STALE)
    if problems:
        status, message = "attention", " ".join(problems)
    elif not enabled:
        status = "off"
        message = "Off. Open positions still sell on time." if held else "Off. Press Start to begin; no real money is used."
    elif silent:
        status, message = "stale", "The worker has not checked prices for over two minutes."
    elif stale:
        status, message = "stale", f"No fresh prices for {', '.join(stale)}. {error or ''}".strip()
    else:
        status, message = "running", "Running with simulated money on live Coinbase prices."
    boundary = floor_boundary(now)
    pending_now = enabled and evaluated is not None and evaluated < boundary and now <= boundary + GRACE
    return {
        "enabled": enabled, "status": status, "message": message, "last_checked_at": _iso(checked),
        "next_decision_at": (boundary if pending_now else boundary + FOUR_HOURS).isoformat(),
        "markets": views, "accounts": account_views, "decisions": decisions,
    }
