"""Deterministic paper-entry limits, independent of research scores and the LLM."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from zoneinfo import ZoneInfo

from app.broker import BrokerError, require_recent_trade

ZERO = Decimal("0")


def _number(value, message: str, *, minimum: Decimal | None = None, above: Decimal | None = None) -> Decimal:
    """A finite broker/FX number within bounds, or a refusal. Unknown is never treated as zero."""
    try:
        number = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise BrokerError(message, 409) from exc
    if not number.is_finite() or (minimum is not None and number < minimum) or (above is not None and number <= above):
        raise BrokerError(message, 409)
    return number


def _symbol(item: dict, message: str) -> str:
    symbol = str(item.get("symbol") or "").strip()
    if not symbol:
        raise BrokerError(message, 409)
    return symbol


def checked_rate(rate: dict) -> Decimal:
    try:
        fx = Decimal(str(rate["usd_per_eur"]))
        age = (datetime.now(timezone.utc).date() - datetime.fromisoformat(rate["reference_date"]).date()).days
        if not fx.is_finite() or fx <= 0 or not 0 <= age <= 7:
            raise ValueError()
        return fx
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise BrokerError("A valid ECB reference no more than seven days old is required for new risk.", 409) from exc


def portfolio(broker, fx: Decimal) -> dict:
    """Include manual holdings and pending buys, not just active strategy plans."""
    positions = broker.all_positions()
    orders = broker.all_open_orders()
    if len(orders) >= 500:
        raise BrokerError("Too many open orders to establish a complete exposure snapshot.", 409)
    exposure = ZERO
    reserved = ZERO
    symbols = set()
    for position in positions:
        invalid = "Invalid broker position valuation; no new entry."
        symbols.add(_symbol(position, invalid))
        exposure += abs(_number(position.get("market_value"), invalid))
    for order in orders:
        if order.get("side") != "buy":
            continue
        invalid = "Invalid open-buy reservation; no new entry."
        symbol = _symbol(order, invalid)
        symbols.add(symbol)
        if order.get("notional") is not None:
            cost = _number(order["notional"], invalid, above=ZERO)  # Conservative: reserve full notional.
        else:
            filled = order.get("filled_qty")
            remaining = max(ZERO, _number(order.get("qty"), invalid, above=ZERO)
                            - (ZERO if filled is None else _number(filled, invalid, minimum=ZERO)))
            price = order.get("limit_price")
            if price is None:
                trade = broker.latest_trade(symbol)
                require_recent_trade(trade)
                price = _number(trade.get("p"), invalid, above=ZERO) * Decimal("1.02")
            cost = remaining * _number(price, invalid, above=ZERO)
        reserved += cost
    return {"exposure_eur": (exposure + reserved) / fx, "reserved_usd": reserved, "symbols": symbols}


def size_entry(price: Decimal, fx: Decimal, account: dict, settings, held: dict) -> dict:
    price = _number(price, "A valid positive share price is required; no new entry.", above=ZERO)
    fx = _number(fx, "A valid positive EUR/USD rate is required; no new entry.", above=ZERO)
    limit = (price * (1 + Decimal(settings.entry_limit_buffer_bps) / 10000)).quantize(Decimal("0.01"), rounding=ROUND_UP)
    cash = _number(account.get("cash"), "Alpaca did not report a valid cash balance; no new entry.") - held["reserved_usd"]
    if cash <= 0:
        raise BrokerError("No unreserved cash: autopilot does not use margin buying power.", 409)
    remaining = settings.max_total_exposure_eur - held["exposure_eur"]
    budget = min(settings.budget_eur_per_position, remaining, cash / fx) - settings.estimated_buy_fee_eur
    fees = settings.estimated_buy_fee_eur + settings.estimated_sell_fee_eur
    per_share_risk = limit / fx * Decimal(str(settings.hard_floor_pct)) / 100
    risk_qty = (settings.max_risk_eur_per_position - fees) / per_share_risk
    qty = min(int((budget * fx / limit).to_integral_value(rounding=ROUND_DOWN)), int(risk_qty))
    if qty < 1:
        raise BrokerError("One whole share exceeds the cash, exposure, or estimated stop-risk budget after fees.", 409)
    return {"qty": qty, "limit_usd": limit, "cost_eur": limit * qty / fx + settings.estimated_buy_fee_eur,
            "stop_risk_eur": per_share_risk * qty + fees}


def _init(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS risk_circuit (
        id INTEGER PRIMARY KEY CHECK(id=1), day TEXT NOT NULL, day_start_usd TEXT NOT NULL,
        peak_usd TEXT NOT NULL, daily_halted INTEGER NOT NULL DEFAULT 0,
        drawdown_halted INTEGER NOT NULL DEFAULT 0, checked_at TEXT, message TEXT
    )""")


def reset_circuit(path: Path) -> None:
    # Called only after a new, explicitly confirmed autopilot preview.
    with closing(sqlite3.connect(path)) as db, db:
        _init(db)
        db.execute("DELETE FROM risk_circuit")


def circuit(path: Path, account: dict, fx: Decimal, settings) -> list[str]:
    equity = _number(account.get("equity"), "Valid account equity is required for the loss circuit breaker.", above=ZERO)
    now = datetime.now(timezone.utc)
    day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        _init(db)
        row = db.execute("SELECT * FROM risk_circuit WHERE id=1").fetchone()
        start = Decimal(row["day_start_usd"]) if row and row["day"] == day else equity
        peak = max(equity, Decimal(row["peak_usd"])) if row else equity
        daily = bool(row and row["day"] == day and row["daily_halted"]) or (start - equity) / fx >= settings.max_daily_loss_eur
        drawdown = bool(row and row["drawdown_halted"]) or (peak - equity) / peak * 100 >= Decimal(str(settings.max_drawdown_pct))
        reasons = []
        if daily:
            reasons.append("Daily account-equity loss limit reached; new entries paused until next US trading date.")
        if drawdown:
            reasons.append("Account-equity drawdown limit reached; review and explicitly re-confirm autopilot to reset.")
        db.execute("INSERT OR REPLACE INTO risk_circuit VALUES (1, ?, ?, ?, ?, ?, ?, ?)",
                   (day, str(start), str(peak), int(daily), int(drawdown), now.isoformat(), " ".join(reasons)))
    return reasons
