"""What the paper portfolio gained or lost today, for the dashboard.

"Today" is the calendar day in Europe/Berlin. Alpaca only knows the change since
the previous US close, so Alpaca's calendar decides whether that change belongs
to today at all: before today's US session opens, and on days without one, the
broker would still report the last session's move. Anything that cannot be
established is reported as unavailable, never as zero.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, time as clock_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from app import market, performance, risk
from app.broker import BrokerError, decimal_text

BERLIN = ZoneInfo("Europe/Berlin")
CACHE_SECONDS = 15
CALENDAR_LOOKBACK_DAYS = 10  # Longer than any regular closure, so it always contains a session.
ZERO = Decimal("0")
MEASURES = ("Whole Alpaca paper account, before tax, including manual paper trades and open positions; "
            "cash transfers or an account reset would count too.")
CRYPTO_BASIS = ("Simulated crypto account C since midnight in Berlin, after simulated fees and slippage and before tax, "
                "including open positions. The control accounts A and B are not counted.")

_lock = threading.Lock()
_cache: dict | None = None


def _fetch(broker_factory, day: date) -> tuple[dict, list[dict]]:
    with broker_factory() as broker:
        return broker.account(), broker.calendar(day - timedelta(days=CALENDAR_LOOKBACK_DAYS), day)


def _broker_snapshot(broker_factory, day: date, cache_seconds: float) -> tuple[dict, list[dict]]:
    """Account and calendar. Failures are cached as well, so polling does not hammer a broker that is down."""
    global _cache
    if cache_seconds <= 0:
        return _fetch(broker_factory, day)
    with _lock:  # Held during the fetch: simultaneous polls share one broker call.
        key = (broker_factory, day)
        if _cache is None or _cache["key"] != key or time.monotonic() - _cache["at"] >= cache_seconds:
            try:
                result, error = _fetch(broker_factory, day), None
            except BrokerError as exc:
                result, error = None, exc
            _cache = {"key": key, "at": time.monotonic(), "result": result, "error": error}
        result, error = _cache["result"], _cache["error"]
    if error is not None:
        raise BrokerError(str(error), error.status_code)
    return result


def _amount(account: dict, field: str) -> Decimal:
    value = Decimal(str(account[field]))
    if not value.is_finite():
        raise ValueError(field)
    return value


def _utc(text: str) -> str:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()


def _day_text(day: str) -> str:
    return date.fromisoformat(day).strftime("%d.%m.%Y")


def _account_change(broker_factory, rate_provider, day: date, now: datetime, cache_seconds: float) -> dict:
    account, calendar = _broker_snapshot(broker_factory, day, cache_seconds)
    if account["currency"] != "USD":
        raise BrokerError("Today's change expects a USD Alpaca paper account.", 409)
    equity = _amount(account, "equity")
    try:
        fx = risk.checked_rate(rate_provider())
    except (BrokerError, ArithmeticError) as exc:
        raise BrokerError("No valid recent EUR/USD reference rate, so today's change cannot be shown in EUR.", 503) from exc
    sessions = sorted((market._session(date.fromisoformat(item["date"]), market._clock_time(item["open"]),
                                       market._clock_time(item["close"])) for item in calendar), key=lambda item: item["date"])
    if not sessions:
        raise BrokerError("Alpaca's market calendar is unavailable, so the change cannot be assigned to a day.", 503)
    result = {"equity_eur": decimal_text(equity / fx)}
    current = sessions[-1] if sessions[-1]["date"] == day.isoformat() else None
    previous = [item for item in sessions if item["date"] < day.isoformat()]
    if current is None or now < datetime.fromisoformat(current["open_at"]):
        reason = "there is no US session today (weekend or holiday)" if current is None else "today's US session has not opened yet"
        last = f" The last session, {_day_text(previous[-1]['date'])}, belongs to that day and is not repeated here." if previous else ""
        return {**result, "change_eur": "0.00", "change_pct": "0.00", "basis": f"0.00 because {reason}.{last} {MEASURES}"}
    last_equity = _amount(account, "last_equity")
    if last_equity <= 0:
        raise BrokerError("Alpaca reports no account value for the previous US close, so today's change is unknown.", 409)
    change = equity - last_equity
    since = f"the previous US close ({_day_text(previous[-1]['date'])})" if previous else "the previous US close"
    phase = "still open" if now < datetime.fromisoformat(current["close_at"]) else "closed"
    return {**result, "change_eur": decimal_text(change / fx), "change_pct": decimal_text(change / last_equity * 100),
            "basis": f"Change since {since}, for the US session of {_day_text(current['date'])} ({phase}). {MEASURES} "
                     "Converted at the latest ECB reference rate; currency movements are not included."}


def _stocks(broker_factory, rate_provider, day: date, now: datetime, cache_seconds: float) -> dict:
    error = None
    try:
        return {"available": True, **_account_change(broker_factory, rate_provider, day, now, cache_seconds), "error": None}
    except BrokerError as exc:
        error = str(exc)
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        logging.warning("Unexpected Alpaca reply for today's change", exc_info=True)
        error = "Alpaca returned incomplete account data, so today's change is unknown."
    return {"available": False, "change_eur": None, "change_pct": None, "equity_eur": None,
            "basis": f"Unknown right now, not zero. When available: change since the previous US close. {MEASURES}", "error": error}


def _crypto(path: Path, crypto_today) -> tuple[dict, list[dict]]:
    try:
        reported = crypto_today(path)
        change = reported["change_eur"] if reported["available"] else None
        if change is not None and not Decimal(str(change)).is_finite():
            raise ValueError("change_eur")
        part = {"available": change is not None, "change_eur": None if change is None else decimal_text(change),
                "realized_eur": decimal_text(reported["realized_eur"])}
        trades = [{"at": _utc(item["at"]), "kind": "crypto", "symbol": item["symbol"], "net_eur": decimal_text(item["net_eur"])}
                  for item in reported["trades"]]
    except Exception:  # Display-only: a crypto problem must not hide the stock figures.
        logging.exception("Today's crypto result is unavailable")
        part, trades = {"available": False, "change_eur": None, "realized_eur": "0.00"}, []
    return {**part, "account": "C", "basis": CRYPTO_BASIS}, trades


def today(path: Path, broker_factory, rate_provider, crypto_today, *, now: datetime | None = None,
          cache_seconds: float = 0) -> dict:
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(BERLIN).date()
    # Two local midnights, not 24 hours: the clock-change days last 23 or 25 hours.
    start, end = (datetime.combine(value, clock_time(), BERLIN).astimezone(timezone.utc) for value in (day, day + timedelta(days=1)))
    closed, unknown = performance.closed_between(path, start, end)
    stocks = _stocks(broker_factory, rate_provider, day, now, cache_seconds)
    stocks.update(realized_net_eur=decimal_text(sum((trade["net_eur"] for trade in closed), ZERO)), closed_trades=len(closed))
    crypto, crypto_trades = _crypto(path, crypto_today)
    trades = [{"at": trade["exit_at"], "kind": "stock", "symbol": trade["symbol"], "net_eur": decimal_text(trade["net_eur"])}
              for trade in closed] + crypto_trades
    trades.sort(key=lambda item: datetime.fromisoformat(item["at"]), reverse=True)

    parts = [Decimal(part["change_eur"]) for part in (stocks, crypto) if part["available"]]
    notes = ["Paper trading and simulation only; no real money was earned or lost."]
    if closed:
        notes.append("Realised stock results are estimates after fees and tax. They are already part of the account change and are not added to the total.")
    if unknown:
        notes.append(f"{unknown} stock sale(s) today have no known result (missing exchange rate or purchase price) and are not in the realised figure.")
    if not stocks["available"]:
        notes.append("The stock account is missing from the total.")
    if not crypto["available"]:
        notes.append("The crypto simulation is missing from the total: it has not been started or has no current price.")
    return {
        "date": day.isoformat(), "timezone": "Europe/Berlin", "as_of": now.astimezone(timezone.utc).isoformat(),
        "total_eur": decimal_text(sum(parts, ZERO)) if parts else None, "complete": len(parts) == 2,
        "stocks": stocks, "crypto": crypto, "trades": trades, "notes": notes,
    }
