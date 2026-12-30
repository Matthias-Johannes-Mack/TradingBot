"""Pure strategy, risk and ledger rules shared by the live worker and the replay.

Nothing here reads a clock, the network or the database. Callers pass the time
and the prices, so the same inputs always give the same decisions.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, localcontext

from app.crypto.feed import FOUR_HOURS, UNIVERSE, Candle, aggregate

ZERO = Decimal(0)
CENT = Decimal("0.01")
QTY_STEP = Decimal("0.00000001")
HISTORY = 20
HOLD = timedelta(hours=4)
BUY_EXPIRY = timedelta(seconds=60)
MAX_TRADE_AGE = timedelta(seconds=60)


class LedgerError(ValueError):
    """A fill that would overspend, oversell or trade nothing."""


@dataclass(frozen=True)
class Costs:
    fee: Decimal = Decimal("0.001")
    slippage: Decimal = Decimal("0.0005")

    def times(self, multiplier: int) -> Costs:
        return Costs(self.fee * multiplier, self.slippage * multiplier)


@dataclass(frozen=True)
class Rule:
    id: str
    name: str
    role: str
    text: str
    z_max: Decimal
    needs_volume: bool
    slots: int
    daily_cap: int
    loss_limit: int
    pause: timedelta
    start: Decimal = Decimal(1000)
    size_eur: Decimal | None = None       # fixed order size, or
    size_share: Decimal | None = None     # share of marked equity (compounding)
    min_order: Decimal = ZERO
    pairs: tuple[str, ...] = UNIVERSE[:2]
    target: Decimal | None = None


RULES = {rule.id: rule for rule in (
    Rule("A", "Price only", "control",
         "Buys EUR 100 of BTC or ETH when the price is at least 2 deviations below its 80-hour average, and sells 4 hours later.",
         Decimal("-2"), False, 1, 1, 2, timedelta(hours=72), size_eur=Decimal(100)),
    Rule("B", "Price + volume", "control",
         "Same as A, but only when trading volume is also above its 80-hour average.",
         Decimal("-2"), True, 1, 1, 2, timedelta(hours=72), size_eur=Decimal(100)),
    Rule("C", "Aggressive", "aggressive",
         "Buys EUR 400 each of BTC and ETH when the price is at least 1.25 deviations below its 80-hour average, and sells 4 hours later.",
         Decimal("-1.25"), False, 2, 4, 3, timedelta(hours=24), size_eur=Decimal(400)),
    Rule("D", "EUR 20 challenge", "challenge",
         "Puts a quarter of the account into each of up to 4 of 8 coins that are at least 1.25 deviations below their 80-hour average, and sells 4 hours later.",
         Decimal("-1.25"), False, 4, 8, 3, timedelta(hours=24), start=Decimal(20), size_share=Decimal("0.25"),
         min_order=Decimal(1), pairs=UNIVERSE, target=Decimal(1_000_000)),
)}


@dataclass(frozen=True)
class Signal:
    """What one pair looked like at one boundary. `problem` means it cannot be scored."""
    pair: str
    z: Decimal | None = None
    volume_ratio: Decimal | None = None
    volume_above: bool = False
    candle_end: datetime | None = None
    problem: str | None = None
    partial: bool = False


@dataclass(frozen=True)
class Order:
    id: str
    pair: str
    side: str
    submitted_at: datetime
    size_eur: Decimal = ZERO              # buys only; a sale is always the full position
    why: str = ""

    @property
    def expires_at(self) -> datetime | None:
        return self.submitted_at + BUY_EXPIRY if self.side == "buy" else None


@dataclass(frozen=True)
class Position:
    pair: str
    qty: Decimal
    entry_price: Decimal
    entry_at: datetime
    cost: Decimal                         # cash paid including the entry fee

    @property
    def exit_due_at(self) -> datetime:
        return self.entry_at + HOLD


@dataclass(frozen=True)
class Fill:
    order_id: str
    pair: str
    side: str
    at: datetime
    reference: Decimal
    price: Decimal
    qty: Decimal
    fee: Decimal
    slippage: Decimal
    cash_change: Decimal
    net: Decimal | None = None            # sales only


@dataclass(frozen=True)
class Event:
    """One order transition: submitted, filled, expired, cancelled or rejected."""
    kind: str
    order: Order
    at: datetime
    fill: Fill | None = None
    reason: str = ""


@dataclass(frozen=True)
class Decision:
    at: datetime
    pair: str | None
    action: str                           # buy, sell, skip or pause
    reason: str


@dataclass
class Account:
    rule: Rule
    cash: Decimal
    positions: dict[str, Position] = field(default_factory=dict)
    pending: dict[str, Order] = field(default_factory=dict)
    entries: dict[date, int] = field(default_factory=dict)       # filled buys per UTC day
    last_exit: dict[str, datetime] = field(default_factory=dict)
    streak: int = 0
    paused_until: datetime | None = None
    closed: int = 0
    wins: int = 0
    losses: int = 0
    fees: Decimal = ZERO
    realized: Decimal = ZERO
    peak: Decimal = ZERO
    drawdown_pct: Decimal = ZERO

    @classmethod
    def new(cls, rule: Rule) -> Account:
        return cls(rule, rule.start, peak=rule.start)

    def equity(self, prices: Mapping[str, Decimal]) -> Decimal:
        """Cash plus holdings at the last known price (entry price until one is known)."""
        return self.cash + sum((p.qty * prices.get(p.pair, p.entry_price) for p in self.positions.values()), ZERO)

    def mark(self, equity: Decimal) -> None:
        self.peak = max(self.peak, equity)
        if self.peak > 0:
            self.drawdown_pct = max(self.drawdown_pct, (self.peak - equity) / self.peak * 100)

    def refresh_pause(self, now: datetime) -> None:
        if self.paused_until is not None and now >= self.paused_until:
            self.paused_until = None
            self.streak = 0

    def free_cash(self, costs: Costs) -> Decimal:
        reserved = sum((o.size_eur for o in self.pending.values() if o.side == "buy"), ZERO)
        return self.cash - reserved * (1 + costs.fee)


# --- Signals ---------------------------------------------------------------

def coin(pair: str) -> str:
    return pair.split("-")[0]


def score(closes: list[Decimal], volumes: list[Decimal]) -> tuple[Decimal | None, Decimal, bool]:
    """z-score, volume ratio and strict volume test of the last item against the 20 before it."""
    if len(closes) != HISTORY + 1 or len(volumes) != HISTORY + 1:
        raise ValueError("Exactly 21 candles are required")
    # Extra digits so that an exact -2 stays exactly -2.
    with localcontext() as context:
        context.prec = 50
        prior = closes[:-1]
        mean = sum(prior, ZERO) / HISTORY
        variance = sum(((price - mean) ** 2 for price in prior), ZERO) / HISTORY
        volume_mean = sum(volumes[:-1], ZERO) / HISTORY
        z = (closes[-1] - mean) / variance.sqrt() if variance > 0 else None
        return z, volumes[-1] / volume_mean, volumes[-1] > volume_mean


def build_signal(pair: str, hourly: Mapping[datetime, Candle], boundary: datetime) -> Signal:
    """Score `pair` at `boundary` using only candles that ended at or before it."""
    candles, partial = [], False
    for back in range(HISTORY + 1, 0, -1):
        candle, missing = aggregate(hourly, boundary - FOUR_HOURS * back)
        if candle is None:
            return Signal(pair, candle_end=boundary, problem=f"{missing} hours of price history are missing")
        partial = partial or missing > 0
        candles.append(candle)
    z, ratio, above = score([c.close for c in candles], [c.volume for c in candles])
    return Signal(pair, z, ratio, above, boundary, None if z is not None else "the price did not move at all", partial)


def describe(z: Decimal) -> str:
    return f"{abs(z):.2f} deviations {'below' if z < 0 else 'above'} its 80-hour average"


# --- Entry decisions -------------------------------------------------------

def _account_block(account: Account, boundary: datetime, now: datetime) -> str | None:
    rule = account.rule
    if account.paused_until is not None:
        return f"{rule.loss_limit} losses in a row, so buying is paused until {account.paused_until:%d %b %H:%M} UTC"
    buying = sum(order.side == "buy" for order in account.pending.values())
    if account.entries.get(now.date(), 0) + buying >= rule.daily_cap:
        return f"the limit of {rule.daily_cap} buy{'s' if rule.daily_cap > 1 else ''} per UTC day is reached"
    if len(_busy(account, boundary)) >= rule.slots:
        return "the one allowed position is in use" if rule.slots == 1 else f"all {rule.slots} positions are in use"
    return None


def _busy(account: Account, boundary: datetime) -> set[str]:
    """Pairs holding a slot at the boundary, even if an exit settled moments after it."""
    return set(account.positions) | set(account.pending) | {p for p, at in account.last_exit.items() if at >= boundary}


def decide(account: Account, boundary: datetime, now: datetime, signals: Mapping[str, Signal],
           prices: Mapping[str, Decimal], costs: Costs) -> tuple[list[Decision], list[Event]]:
    """Evaluate one boundary once: submits buys on `account` and explains every outcome."""
    rule = account.rule
    account.refresh_pause(now)
    decisions, events = [], []
    unusable = [s for s in (signals[p] for p in rule.pairs) if s.problem or s.z is None]
    if unusable:
        names = ", ".join(f"{coin(s.pair)} ({s.problem or 'no score'})" for s in unusable)
        decisions.append(Decision(now, unusable[0].pair if len(unusable) == 1 else None, "skip", f"Not considered: {names}."))
    scored = sorted((s for s in (signals[p] for p in rule.pairs) if not s.problem and s.z is not None),
                    key=lambda s: (s.z, UNIVERSE.index(s.pair)))
    cheap = [s for s in scored if s.z <= rule.z_max]
    candidates = [s for s in cheap if s.volume_above or not rule.needs_volume]
    if not candidates:
        if cheap:
            s = cheap[0]
            decisions.append(Decision(now, s.pair, "skip", f"No buy: {coin(s.pair)} is {describe(s.z)}, but its volume is only "
                                                           f"{s.volume_ratio * 100:.0f}% of normal and must be above 100%."))
        elif scored:
            s = scored[0]
            decisions.append(Decision(now, s.pair, "skip", f"No buy: the lowest coin, {coin(s.pair)}, is {describe(s.z)}; "
                                                           f"the rule needs {abs(rule.z_max)} below."))
        return decisions, events

    equity = account.equity(prices)
    for s in candidates:
        block = None
        if s.pair in _busy(account, boundary):
            block = "it is already held or on order"
        else:
            block = _account_block(account, boundary, now)
            if block and events:
                block = f"{', '.join(coin(e.order.pair) for e in events)} had the lower score and {block}"
        size = rule.size_eur or ZERO
        if block is None:
            free = account.free_cash(costs)
            if rule.size_share is not None:
                # The last slot shrinks to the cash left after fees; nothing is borrowed.
                size = min(equity * rule.size_share, free / (1 + costs.fee)).quantize(CENT, ROUND_DOWN)
                if size < max(rule.min_order, CENT):
                    block = f"the order of EUR {max(size, ZERO):.2f} would be below the EUR {rule.min_order:.2f} minimum"
            elif size * (1 + costs.fee) > free:
                block = f"only EUR {free:.2f} is free and EUR {size:.2f} plus the fee is needed"
        if block:
            decisions.append(Decision(now, s.pair, "skip", f"No {coin(s.pair)} buy at {describe(s.z)}: {block}."))
            continue
        why = f"price {describe(s.z)}"
        order = Order(f"{rule.id}-{s.pair}-buy-{now.isoformat()}", s.pair, "buy", now, size, why)
        account.pending[s.pair] = order
        events.append(Event("submitted", order, now))
        decisions.append(Decision(now, s.pair, "buy", f"Ordered EUR {size:.2f} of {coin(s.pair)}: {why}."))
    return decisions, events


# --- Orders ----------------------------------------------------------------

def submit_exits(account: Account, now: datetime) -> list[Event]:
    """One full sale per position that is due and has none pending. No limit can block it."""
    events = []
    for position in sorted(account.positions.values(), key=lambda p: (p.exit_due_at, p.pair)):
        if now >= position.exit_due_at and position.pair not in account.pending:
            order = Order(f"{account.rule.id}-{position.pair}-sell-{position.entry_at.isoformat()}", position.pair, "sell", now)
            account.pending[position.pair] = order
            events.append(Event("submitted", order, now))
    return events


def expire_buys(account: Account, now: datetime) -> list[Event]:
    due = [o for o in account.pending.values() if o.side == "buy" and now >= o.expires_at]
    for order in due:
        del account.pending[order.pair]
    return [Event("expired", o, now, reason=f"The {coin(o.pair)} buy expired: nobody traded it within 60 seconds.") for o in due]


def cancel_buys(account: Account, now: datetime, reason: str) -> list[Event]:
    due = [o for o in account.pending.values() if o.side == "buy"]
    for order in due:
        del account.pending[order.pair]
    return [Event("cancelled", o, now, reason=reason) for o in due]


def eligible(order: Order, trade_at: datetime, observed_at: datetime) -> bool:
    """A trade can fill only if it happened after submission and is still fresh when seen."""
    return (trade_at > order.submitted_at and observed_at - trade_at <= MAX_TRADE_AGE
            and (order.side == "sell" or trade_at <= order.expires_at))


def buy(account: Account, pair: str, qty: Decimal, reference: Decimal, at: datetime, costs: Costs, order_id: str = "") -> Fill:
    price = reference * (1 + costs.slippage)
    value = qty * price
    fee = value * costs.fee
    if qty <= 0:
        raise LedgerError("the quantity rounds to zero")
    if pair in account.positions:
        raise LedgerError("the pair is already held")
    if value + fee > account.cash:
        raise LedgerError("there is not enough cash")
    account.cash -= value + fee
    account.fees += fee
    account.positions[pair] = Position(pair, qty, price, at, value + fee)
    day = at.astimezone(timezone.utc).date()
    account.entries = {d: n for d, n in account.entries.items() if d >= day - timedelta(days=2)}
    account.entries[day] = account.entries.get(day, 0) + 1
    return Fill(order_id, pair, "buy", at, reference, price, qty, fee, qty * (price - reference), -(value + fee))


def sell(account: Account, pair: str, qty: Decimal, reference: Decimal, at: datetime, costs: Costs, order_id: str = "") -> Fill:
    position = account.positions.get(pair)
    if position is None or qty > position.qty:
        raise LedgerError("more would be sold than is held")
    if qty != position.qty:
        raise LedgerError("only the full position can be sold")
    price = reference * (1 - costs.slippage)
    value = qty * price
    fee = value * costs.fee
    net = value - fee - position.cost
    del account.positions[pair]
    account.cash += value - fee
    account.fees += fee
    account.realized += net
    account.closed += 1
    account.last_exit[pair] = at
    account.refresh_pause(at)
    if net < 0:
        account.losses += 1
        account.streak += 1
        if account.streak >= account.rule.loss_limit:
            account.paused_until = at + account.rule.pause
    else:
        account.wins += net > 0
        account.streak = 0
    return Fill(order_id, pair, "sell", at, reference, price, qty, fee, qty * (reference - price), value - fee, net)


def fill_order(account: Account, pair: str, reference: Decimal, at: datetime, costs: Costs) -> Event:
    """Settle the pending order of `pair`; buys pass every limit again at fill time."""
    order = account.pending.pop(pair)
    if order.side == "sell":
        position = account.positions[pair]
        fill = sell(account, pair, position.qty, reference, at, costs, order.id)
        late = int((at - position.exit_due_at).total_seconds() // 60)
        held = "4 hours" + (f" ({late} minutes late)" if late >= 5 else "")
        return Event("filled", order, at, fill, f"Sold {coin(pair)} at EUR {fill.price:.{places(fill.price)}f} after {held}: "
                                                f"{'gained' if fill.net >= 0 else 'lost'} EUR {abs(fill.net):.2f} after costs.")
    account.refresh_pause(at)
    reason = None
    if account.paused_until is not None:
        reason = "a loss pause has started"
    elif account.entries.get(at.date(), 0) >= account.rule.daily_cap:
        reason = "the daily limit is reached"
    else:
        try:
            price = reference * (1 + costs.slippage)
            qty = (order.size_eur / price).quantize(QTY_STEP, ROUND_DOWN)
            fill = buy(account, pair, qty, reference, at, costs, order.id)
            return Event("filled", order, at, fill, f"Bought {coin(pair)} at EUR {fill.price:.{places(fill.price)}f}: {order.why}.")
        except LedgerError as exc:
            reason = str(exc)
    return Event("rejected", order, at, reason=f"The {coin(pair)} buy was refused: {reason}.")


def places(price: Decimal) -> int:
    return 2 if price >= 10 else 4


def max_drawdown(equities: Iterable[Decimal]) -> Decimal:
    account = replace(Account.new(RULES["A"]), peak=ZERO)
    for equity in equities:
        account.mark(equity)
    return account.drawdown_pct
