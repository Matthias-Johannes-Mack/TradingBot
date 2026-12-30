"""Autopilot: turns watchlist evidence into Alpaca paper positions, within limits.

What it does, in order, every automation cycle while it is switched on:
  1. reconciles orders it sent earlier (fills, rejections, crash recovery);
  2. while the US market is open, and at most every ENTRY_INTERVAL seconds:
     * exits an autopilot position when the evidence behind it turns bearish;
     * buys at most one new candidate that clears every gate below.

Every position it opens is handed to a normal automatic plan (app.automation)
with re-entry switched off, so the same stop management protects it: a hard
floor below the fill, and a floor that trails up after a gain. The autopilot
never uses the LLM, never trades outside the paper endpoint, and records the
evidence it acted on for every order it sends.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING
from functools import wraps
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app import research, watchlist, performance, risk
from app.automation import activate_plan, list_plans, set_plan_active, run_cycle as protect_positions
from app.broker import AlpacaPaperBroker, BrokerError, decimal_text, ecb_rate, require_recent_trade
from app.sources import tickers
from app.sources.base import utc_now
from app.strategy import StrategyInput
from app.tax import TaxSettings, minimum_exit_price, exit_estimate

ENTRY_INTERVAL_SECONDS = 300
OPEN_STATES = {"new", "accepted", "pending_new", "partially_filled", "accepted_for_bidding", "pending_replace", "held"}
DEAD_STATES = {"canceled", "expired", "rejected", "done_for_day", "stopped", "suspended"}
ACTION_ORDER = {"SELL": 0, "HOLD": 1, "BUY": 2, "BUY_BLOCKED": 3, "WATCH": 4, "AVOID": 5, "MUTED": 6}
CYCLE_LOCK = threading.RLock()


def serialized(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with CYCLE_LOCK:
            return function(*args, **kwargs)
    return wrapped


class AutopilotSettings(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    # Entry gates.
    min_score: float = Field(default=68, ge=55, le=95)
    min_sources: int = Field(default=2, ge=1, le=5)
    strong_score: float = Field(default=80, ge=60, le=99)
    block_on_caution: bool = True
    min_price_usd: Decimal = Field(default=Decimal("3"), ge=1, le=10000)
    min_iex_dollar_volume_usd: Decimal = Field(default=Decimal("500000"), ge=0)
    cooldown_days: int = Field(default=10, ge=0, le=90)
    # Size and exposure.
    budget_eur_per_position: Decimal = Field(default=Decimal("500"), ge=10, le=100000)
    max_positions: int = Field(default=5, ge=1, le=20)
    max_new_per_day: int = Field(default=2, ge=1, le=10)
    max_risk_eur_per_position: Decimal = Field(default=Decimal("25"), ge=1, le=10000)
    max_total_exposure_eur: Decimal = Field(default=Decimal("2500"), ge=10, le=1000000)
    max_daily_loss_eur: Decimal = Field(default=Decimal("100"), ge=1, le=100000)
    max_drawdown_pct: float = Field(default=5, ge=0.1, le=50)
    entry_limit_buffer_bps: int = Field(default=10, ge=0, le=100)
    estimated_buy_fee_eur: Decimal = Field(default=Decimal("0"), ge=0, le=1000)
    estimated_sell_fee_eur: Decimal = Field(default=Decimal("0"), ge=0, le=1000)
    minimum_net_profit_eur: Decimal = Field(default=Decimal("1"), ge=Decimal("0.01"), le=10000)
    # Protection handed to the automatic plan for every position.
    hard_floor_pct: float = Field(default=8, gt=0, lt=50)
    trail_trigger_pct: float = Field(default=8, gt=0, le=100)
    trail_distance_pct: float = Field(default=6, gt=0, lt=50)
    # Evidence-based exit.
    exit_on_bearish_evidence: bool = True
    exit_score: float = Field(default=38, ge=5, le=49)

    @model_validator(mode="after")
    def ordered_thresholds(self) -> "AutopilotSettings":
        if self.strong_score < self.min_score:
            raise ValueError("The single-source score must be at least the normal buy score.")
        return self


# Starting points offered in the UI. Neither one switches anything on: every
# profile still goes through preview, authorisation and all the gates below.
PROFILES = {
    "balanced": AutopilotSettings(),
    "aggressive": AutopilotSettings(
        min_score=63, min_sources=2, strong_score=74, cooldown_days=4,
        budget_eur_per_position=Decimal("1000"), max_positions=8, max_new_per_day=5,
        max_risk_eur_per_position=Decimal("75"), max_total_exposure_eur=Decimal("8000"),
        max_daily_loss_eur=Decimal("300"), max_drawdown_pct=10, entry_limit_buffer_bps=25,
        hard_floor_pct=7, trail_trigger_pct=5, trail_distance_pct=4,
    ),
}


def profiles() -> dict[str, dict]:
    return {name: settings.model_dump(mode="json") for name, settings in PROFILES.items()}


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def init_db(path: Path) -> None:
    watchlist.init_db(path)
    performance.init_db(path)
    # Creates or migrates the plans table. A database that already holds plans
    # but no autopilot row predates the autopilot: it keeps the balanced limits.
    seed = PROFILES["balanced" if list_plans(path) else "aggressive"]
    with _connect(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS autopilot (
            id INTEGER PRIMARY KEY CHECK (id = 1), enabled INTEGER NOT NULL DEFAULT 0,
            settings_json TEXT NOT NULL, activated_at TEXT, updated_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'off', message TEXT, last_scan_at TEXT, last_checked_at TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS decisions (
            id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, symbol TEXT NOT NULL,
            action TEXT NOT NULL, state TEXT NOT NULL, score REAL, reason TEXT NOT NULL, qty INTEGER,
            price_usd TEXT, order_id TEXT, client_order_id TEXT, plan_id TEXT, evidence_json TEXT
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS decisions_time ON decisions(created_at DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS decisions_symbol ON decisions(symbol, created_at DESC)")
        if db.execute("SELECT 1 FROM autopilot WHERE id = 1").fetchone() is None:
            db.execute("INSERT INTO autopilot (id, enabled, settings_json, updated_at) VALUES (1, 0, ?, ?)",
                       (seed.model_dump_json(), utc_now().isoformat()))


def state(path: Path) -> dict:
    init_db(path)
    with _connect(path) as db:
        row = dict(db.execute("SELECT * FROM autopilot WHERE id = 1").fetchone())
    row["enabled"] = bool(row["enabled"])
    row["settings"] = AutopilotSettings.model_validate_json(row.pop("settings_json")).model_dump(mode="json")
    return row


def settings_of(path: Path) -> AutopilotSettings:
    return AutopilotSettings.model_validate(state(path)["settings"])


def _set_state(path: Path, **fields: object) -> None:
    allowed = {"enabled", "settings_json", "activated_at", "status", "message", "last_scan_at", "last_checked_at"}
    if not fields.keys() <= allowed:
        raise ValueError("Unexpected autopilot field")
    fields["updated_at"] = utc_now().isoformat()
    setters = ", ".join(f"{key} = ?" for key in fields)
    with _connect(path) as db:
        db.execute(f"UPDATE autopilot SET {setters} WHERE id = 1", tuple(fields.values()))


@serialized
def activate(path: Path, settings: AutopilotSettings) -> dict:
    init_db(path)
    risk.reset_circuit(path)
    now = utc_now().isoformat()
    _set_state(path, enabled=1, settings_json=settings.model_dump_json(), activated_at=now,
               status="armed", message="Switched on. Waiting for the next check while the market is open.")
    _decision(path, symbol="*", action="autopilot_on", state="done", score=None,
              reason="Autopilot switched on after preview and explicit confirmation.")
    return state(path)


@serialized
def pause(path: Path) -> dict:
    init_db(path)
    _set_state(path, enabled=0, status="off",
               message="Switched off. Stops on existing positions stay managed by their automatic plans.")
    _decision(path, symbol="*", action="autopilot_off", state="done", score=None,
              reason="Autopilot switched off. No new buys or evidence exits will be sent.")
    return state(path)


def _decision(path: Path, *, symbol: str, action: str, state: str, score: float | None, reason: str,
              qty: int | None = None, price_usd: str | None = None, client_order_id: str | None = None,
              plan_id: str | None = None, evidence: list[dict] | None = None) -> str:
    decision_id = uuid4().hex
    now = utc_now().isoformat()
    with _connect(path) as db:
        db.execute("INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                   (decision_id, now, now, symbol, action, state, score, reason, qty, price_usd,
                    client_order_id, plan_id, json.dumps(evidence or [])))
    return decision_id


def _update_decision(path: Path, decision_id: str, **fields: object) -> None:
    allowed = {"state", "reason", "order_id", "price_usd", "qty"}
    if not fields.keys() <= allowed:
        raise ValueError("Unexpected decision field")
    fields["updated_at"] = utc_now().isoformat()
    setters = ", ".join(f"{key} = ?" for key in fields)
    with _connect(path) as db:
        db.execute(f"UPDATE decisions SET {setters} WHERE id = ?", (*fields.values(), decision_id))


def decisions(path: Path, *, limit: int = 30, symbol: str | None = None) -> list[dict]:
    init_db(path)
    with _connect(path) as db:
        if symbol:
            rows = db.execute("SELECT * FROM decisions WHERE symbol = ? ORDER BY created_at DESC LIMIT ?", (symbol, limit))
        else:
            rows = db.execute("SELECT * FROM decisions ORDER BY created_at DESC LIMIT ?", (limit,))
        result = []
        for row in rows:
            item = dict(row)
            item["evidence"] = json.loads(item.pop("evidence_json") or "[]")
            result.append(item)
        return result


def _pending(path: Path) -> list[dict]:
    with _connect(path) as db:
        return [dict(row) for row in db.execute(
            "SELECT * FROM decisions WHERE action IN ('buy', 'exit') AND state IN ('preparing', 'submitting', 'submitted', 'uncertain')")]


def _buys_today(path: Path) -> int:
    start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with _connect(path) as db:
        return db.execute("SELECT COUNT(*) AS count FROM decisions WHERE action = 'buy' AND created_at >= ? "
                          "AND state NOT IN ('failed', 'not_filled')", (start,)).fetchone()["count"]


def _cooldowns(path: Path, days: int) -> dict[str, str]:
    """Symbols the autopilot closed recently, mapped to when they may be bought again."""
    if days <= 0:
        return {}
    since = (utc_now() - timedelta(days=days)).isoformat()
    result: dict[str, str] = {}
    with _connect(path) as db:
        for row in db.execute("SELECT symbol, MAX(created_at) AS at FROM decisions WHERE action IN ('exit', 'stopped_out') "
                              "AND state NOT IN ('failed', 'not_filled') AND created_at >= ? GROUP BY symbol", (since,)):
            result[row["symbol"]] = (datetime.fromisoformat(row["at"]) + timedelta(days=days)).isoformat()
    return result


def qualifies(row: dict, settings: AutopilotSettings) -> bool:
    return row["score"] >= settings.strong_score or (
        row["score"] >= settings.min_score and row["conviction"] >= settings.min_sources)


def classify(row: dict, settings: AutopilotSettings, context: dict) -> tuple[str, str, list[str]]:
    """What the autopilot intends to do with one symbol, and why, in plain words."""
    symbol = row["symbol"]
    score, conviction = row["score"], row["conviction"]
    cautions = row.get("caution_kinds", [])
    plan = context["autopilot_plans"].get(symbol)
    if plan:
        if settings.exit_on_bearish_evidence and score < settings.exit_score:
            return "SELL", (f"Evidence turned bearish (score {score:.0f} < exit {settings.exit_score:.0f}). "
                            "Exit candidate only: requires reliable EUR basis and a positive after-tax estimate; protective stops remain exempt."), []
        return "HOLD", (f"Held by autopilot plan ({plan['status'].replace('_', ' ')}). "
                        f"Hard floor {settings.hard_floor_pct:g}%, trails {settings.trail_distance_pct:g}% "
                        f"after +{settings.trail_trigger_pct:g}%."), []
    if context["muted"].get(symbol):
        return "MUTED", "Muted: shown for reference, never bought automatically.", []
    if score <= 40:
        return "AVOID", f"Net bearish evidence (score {score:.0f}).", []
    if not qualifies(row, settings):
        need = (f"needs score {settings.min_score:.0f}+ from {settings.min_sources}+ sources, "
                f"or {settings.strong_score:.0f}+ from one")
        return "WATCH", f"Watching: {need}; now {score:.0f} from {conviction} source{'s' if conviction != 1 else ''}.", []
    if settings.block_on_caution and cautions:
        readable = ", ".join(kind.replace("_", " ") for kind in cautions)
        return "WATCH", f"Score {score:.0f} qualifies, but held back by caution flags: {readable}.", []
    blockers = []
    blockers.extend(context.get("source_blockers", {}).get(symbol, []))
    blockers.extend(context.get("risk_blockers", []))
    if not context["enabled"]:
        blockers.append("autopilot is off")
    if symbol in context["manual_plans"]:
        blockers.append("a manual automatic plan already manages this symbol")
    if symbol in context["cooldowns"]:
        blockers.append(f"cooling down after a recent exit until {context['cooldowns'][symbol][:10]}")
    if context["capacity_left"] <= 0:
        blockers.append(f"all {settings.max_positions} position slots are in use")
    if context["buys_left_today"] <= 0:
        blockers.append(f"today's limit of {settings.max_new_per_day} new buys is reached")
    if blockers:
        return "BUY_BLOCKED", f"Buy candidate (score {score:.0f}, {conviction} sources), but " + "; ".join(blockers) + ".", blockers
    return "BUY", (f"Buy candidate: score {score:.0f} from {conviction} source{'s' if conviction != 1 else ''}. "
                   f"Next market-hours check applies cash, risk and exposure caps to a limit buy up to EUR {settings.budget_eur_per_position}."), []


def _context(path: Path, settings: AutopilotSettings, enabled: bool) -> dict:
    plans = list_plans(path)
    autopilot_plans = {plan["symbol"]: plan for plan in plans if plan["active"] and plan.get("origin") == "autopilot"}
    return {
        "enabled": enabled,
        "autopilot_plans": autopilot_plans,
        "manual_plans": {plan["symbol"] for plan in plans if plan["active"] and plan.get("origin") != "autopilot"},
        "muted": {symbol: bool(entry["muted"]) for symbol, entry in watchlist.entries(path).items()},
        "cooldowns": _cooldowns(path, settings.cooldown_days),
        "capacity_left": settings.max_positions - len(autopilot_plans),
        "buys_left_today": settings.max_new_per_day - _buys_today(path),
    }


def board(path: Path) -> dict:
    """The watchlist as the user sees it: every symbol, its evidence, and what the autopilot intends to do."""
    init_db(path)
    current = state(path)
    settings = AutopilotSettings.model_validate(current["settings"])
    scored = research.score_symbols(path, limit=400)
    context = _context(path, settings, current["enabled"])
    context["source_blockers"] = {row["symbol"]: research.entry_source_blockers(path, row) for row in scored}
    if current["status"] in {"risk_halted", "uncertain_order"}:
        context["risk_blockers"] = [current["message"]]
    watchlist.sync_auto(path, scored, keep=set(context["autopilot_plans"]))
    entries = watchlist.entries(path)
    context["muted"] = {symbol: bool(entry["muted"]) for symbol, entry in entries.items()}
    by_symbol = {row["symbol"]: row for row in scored}
    symbols = set(entries) | set(context["autopilot_plans"])
    radar = {row["symbol"] for row in watchlist.radar(scored, symbols)}
    rows = []
    for symbol in symbols | radar:
        row = by_symbol.get(symbol) or {"symbol": symbol, "score": 50.0, "conviction": 0, "sources": {},
                                         "caution_kinds": [], "evidence": [], "net_evidence": 0.0,
                                         "last_event_at": None, "supporting_count": 0, "cautionary_count": 0}
        action, reason, blockers = classify(row, settings, context)
        entry = entries.get(symbol, {})
        plan = context["autopilot_plans"].get(symbol)
        rows.append({
            **{key: row[key] for key in ("symbol", "score", "conviction", "sources", "caution_kinds",
                                         "net_evidence", "last_event_at", "supporting_count", "cautionary_count")},
            "name": tickers.company_name(symbol),
            "evidence": row["evidence"][:4],
            "origin": "radar" if symbol in radar else entry.get("origin", "autopilot"),
            "note": entry.get("note"), "muted": bool(entry.get("muted")),
            "action": action, "reason": reason, "blockers": blockers,
            "plan": {"id": plan["id"], "status": plan["status"], "last_error": plan.get("last_error"),
                     "last_entry_usd": plan.get("last_entry_usd"), "high_water_usd": plan.get("high_water_usd")} if plan else None,
        })
    rows.sort(key=lambda item: (ACTION_ORDER.get(item["action"], 9), -item["score"]))
    public = {key: current[key] for key in ("enabled", "settings", "activated_at", "status", "message",
                                            "last_scan_at", "last_checked_at")}
    public.update({"positions_used": len(context["autopilot_plans"]), "buys_today": _buys_today(path),
                   "entry_interval_seconds": ENTRY_INTERVAL_SECONDS})
    return {"generated_at": utc_now().isoformat(), "rows": rows, "autopilot": public,
            "decisions": decisions(path, limit=25),
            "thresholds": {"watch_score": watchlist.WATCH_SCORE, "drop_score": watchlist.DROP_SCORE}}


# --- Broker-side screening -------------------------------------------------

_screen_lock = threading.Lock()
_screen_cache: dict[tuple[str, str, str], str] = {}


def _screen(broker: AlpacaPaperBroker, symbol: str, settings: AutopilotSettings) -> tuple[str | None, Decimal | None]:
    """Returns (reason it fails, None) or (None, latest IEX price). Daily failures are cached."""
    day = utc_now().date().isoformat()
    key = (symbol, day, settings.model_dump_json())
    with _screen_lock:
        cached = _screen_cache.get(key)
    if cached:
        return cached, None

    def fail(reason: str, cache: bool = True) -> tuple[str, None]:
        if cache:
            with _screen_lock:
                _screen_cache[key] = reason
        return reason, None

    try:
        asset = broker.asset(symbol)
    except BrokerError as exc:
        return fail(f"Alpaca asset check unavailable: {exc}", cache=False)
    if asset.get("class") != "us_equity" or not asset.get("tradable") or asset.get("status") != "active":
        return fail("not an active, tradable US equity at Alpaca")
    if broker.position(symbol):
        return fail("an Alpaca position already exists outside the autopilot", cache=False)
    if broker.open_orders(symbol):
        return fail("open Alpaca orders already exist for this symbol", cache=False)
    trade = broker.latest_trade(symbol)
    try:
        require_recent_trade(trade)
    except BrokerError:
        return fail("no IEX trade in the last 5 minutes; too illiquid for stop management", cache=False)
    price = Decimal(str(trade["p"]))
    if price < settings.min_price_usd:
        return fail(f"price ${decimal_text(price)} is below the ${settings.min_price_usd} minimum")
    if settings.min_iex_dollar_volume_usd > 0:
        bars = broker.candles(symbol, "1Day")[-20:]
        if len(bars) < 10:
            return fail("not enough daily history on IEX")
        volume = sum(Decimal(str(bar.get("c", 0))) * Decimal(str(bar.get("v", 0))) for bar in bars) / len(bars)
        if volume < settings.min_iex_dollar_volume_usd:
            return fail(f"average IEX dollar volume ${volume:,.0f} is below ${settings.min_iex_dollar_volume_usd:,.0f}")
    return None, price


# --- The cycle ---------------------------------------------------------------

def _tax_settings(settings: AutopilotSettings) -> TaxSettings:
    return TaxSettings(buy_fee_eur=settings.estimated_buy_fee_eur, sell_fee_eur=settings.estimated_sell_fee_eur,
                       minimum_net_profit_eur=settings.minimum_net_profit_eur)


def _record_fill(path: Path, order: dict, plan: dict | None, fx: dict | None, reason: str, score=None) -> None:
    if plan and Decimal(str(order.get("filled_qty") or "0")) > 0:
        performance.record_fill(path, order, plan_id=plan["id"], fx=fx,
                                tax_settings=TaxSettings.model_validate(plan["strategy"].get("tax", {})),
                                reason=reason, score=score)


def _reconcile(path: Path, broker: AlpacaPaperBroker, plans_by_id: dict[str, dict], fx: dict | None = None) -> None:
    for item in _pending(path):
        plan = plans_by_id.get(item["plan_id"] or "")
        if item["state"] == "preparing":
            # This phase is committed before canceling any stop. No sell can
            # have been submitted until the durable phase becomes submitting.
            if plan:
                set_plan_active(path, plan["id"], True, status="armed", message="Recovered interrupted exit preparation; protective management resumed.")
            _update_decision(path, item["id"], state="failed", reason=item["reason"] + " | Interrupted before sell submission; stop management resumed.")
            continue
        order = broker.order_by_client_id(item["client_order_id"]) if item["client_order_id"] else None
        if order is None:
            age = utc_now() - datetime.fromisoformat(item["created_at"])
            if item["state"] != "uncertain" and age > timedelta(minutes=2):
                _update_decision(path, item["id"], state="uncertain",
                                 reason=item["reason"] + " | Broker outcome unknown; new entries blocked pending reconciliation.")
            continue
        _record_fill(path, order, plan, fx, item["reason"], item["score"])
        status = order.get("status")
        if status == "filled":
            _update_decision(path, item["id"], state="filled", order_id=order.get("id"),
                             price_usd=order.get("filled_avg_price"), qty=int(float(order.get("filled_qty") or item["qty"] or 0)))
            if item["action"] == "exit" and plan and plan["status"] == "autopilot_exit":
                set_plan_active(path, plan["id"], False, status="closed_by_evidence",
                                message=f"Evidence exit filled at ${order.get('filled_avg_price')}; plan closed.")
        elif status in DEAD_STATES:
            partially_filled = Decimal(str(order.get("filled_qty") or "0")) > 0
            _update_decision(path, item["id"], state="partial_fill" if partially_filled else "not_filled", order_id=order.get("id"),
                             reason=item["reason"] + f" | Alpaca status: {status}.")
            if item["action"] == "buy" and plan and plan["active"] and not partially_filled:
                set_plan_active(path, plan["id"], False, status="autopilot_buy_not_filled",
                                message=f"Autopilot buy ended as {status}; plan paused.")
            elif item["action"] == "exit" and plan and not plan["active"]:
                set_plan_active(path, plan["id"], True, status="armed",
                                message=f"Autopilot exit ended as {status}; stop management resumed.")
        elif item["state"] in {"submitting", "uncertain"}:
            _update_decision(path, item["id"], state="submitted", order_id=order.get("id"))
    # A plan-owned protective exit filled: the automatic plan reports its
    # re-entry levels as exhausted, because the autopilot switched re-entry off.
    for plan in plans_by_id.values():
        if plan["active"] and plan.get("origin") == "autopilot" and plan["status"] == "reentry_levels_exhausted":
            if plan.get("last_stop_order_id"):
                stop = broker.order(plan["last_stop_order_id"])
                _record_fill(path, stop, plan, fx, "Protective stop filled (loss exits permitted).")
            set_plan_active(path, plan["id"], False, status="closed_by_stop",
                            message="Protective stop filled; autopilot closed this plan.")
            _decision(path, symbol=plan["symbol"], action="stopped_out", state="done", score=None,
                      reason="The protective stop filled. The symbol is on cooldown before any new buy.",
                      plan_id=plan["id"])


def _exit(path: Path, broker: AlpacaPaperBroker, plan: dict, row: dict, settings: AutopilotSettings,
          fx: dict) -> None:
    symbol = plan["symbol"]
    position = broker.position(symbol)
    if not position:
        return
    qty = Decimal(str(position.get("qty", "0")))
    if qty <= 0 or qty != qty.to_integral_value():
        return
    # Evidence deterioration is not permission to bypass the user's net-profit
    # rule. Only the independent protective-stop path may realize a loss.
    basis = performance.basis_for_plan(path, plan["id"])
    trade = broker.latest_trade(symbol)
    require_recent_trade(trade)
    rate = risk.checked_rate(fx)
    tax = TaxSettings.model_validate(plan["strategy"].get("tax", {}))
    if not basis or Decimal(str(basis["remaining_qty"])) != qty:
        _decision(path, symbol=symbol, action="exit_blocked", state="done", score=row["score"],
                  reason="Bearish evidence, but reliable recorded EUR acquisition basis is missing. Protective stop stays active.", plan_id=plan["id"])
        return
    minimum = minimum_exit_price(basis_total_eur=Decimal(str(basis["basis_eur"])), quantity=int(qty), settings=tax)
    # A small FX buffer, plus a binding USD minimum; future FX/tax can differ.
    limit = max(minimum * rate * Decimal("1.0025"), Decimal(str(trade["p"])) * Decimal("0.999"))
    limit = limit.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    if limit > Decimal(str(trade["p"])) or not exit_estimate(
        basis_total_eur=Decimal(str(basis["basis_eur"])), sale_price_eur=limit / rate, quantity=int(qty), settings=tax,
    )["meets_minimum"]:
        _decision(path, symbol=symbol, action="exit_blocked", state="done", score=row["score"],
                  reason="Evidence exit would miss the after-tax profit minimum including estimated fees. Protective stop stays active.", plan_id=plan["id"])
        return
    owner = f"guardrail-auto-{plan['id'][:12]}-"
    sells = [order for order in broker.open_orders(symbol) if order.get("side") == "sell"]
    if any(not str(order.get("client_order_id", "")).startswith(owner) for order in sells):
        _decision(path, symbol=symbol, action="exit", state="failed", score=row["score"],
                  reason="Bearish evidence, but a sell order the autopilot does not own exists. Review Alpaca orders.")
        return
    client_id = "guardrail-autopilot-exit-" + uuid4().hex[:16]
    reason = (f"Net-profit-gated IOC limit exit of {int(qty)} {symbol} at ${limit}: evidence score {row['score']:.0f}. "
              "Estimated 26.375% tax, fees and observation-time EUR basis; future FX may differ.")
    decision_id = _decision(path, symbol=symbol, action="exit", state="preparing", score=row["score"],
                            reason=reason, qty=int(qty), price_usd=str(limit), client_order_id=client_id, plan_id=plan["id"],
                            evidence=row["evidence"][:3])
    set_plan_active(path, plan["id"], False, status="autopilot_exit", message=reason)
    try:
        for order in sells:
            broker.cancel(order["id"])
            for _ in range(10):
                current = broker.order(order["id"])
                if current.get("status") == "canceled":
                    break
                if current.get("status") == "filled":
                    raise BrokerError("Protective stop filled during exit preparation; no second sell sent.", 409)
                time.sleep(0.5)
            else:
                raise BrokerError("Stop cancellation is not yet confirmed; no evidence sell sent.", 409)
        remaining = broker.position(symbol)
        if not remaining or Decimal(str(remaining["qty"])) != qty:
            raise BrokerError("Position changed during cancellation; no evidence sell sent.", 409)
    except BrokerError as exc:
        _update_decision(path, decision_id, state="failed", reason=f"{reason} | {exc}")
        set_plan_active(path, plan["id"], True, status="armed", message="Exit preparation interrupted; stop management resumed.")
        return
    _update_decision(path, decision_id, state="submitting")
    try:
        order = broker.submit({"symbol": symbol, "qty": str(int(qty)), "side": "sell", "type": "limit",
                               "limit_price": str(limit), "time_in_force": "ioc", "client_order_id": client_id})
    except BrokerError as exc:
        if broker.order_by_client_id(client_id) is None:
            if exc.outcome_unknown:
                _update_decision(path, decision_id, state="uncertain", reason=f"{reason} | {exc}; reconcile before sending another sell.")
            else:
                _update_decision(path, decision_id, state="failed", reason=f"{reason} | {exc}")
                set_plan_active(path, plan["id"], True, status="armed", message="Evidence exit rejected; protective management resumed.")
        return
    _update_decision(path, decision_id, state="submitted", order_id=order.get("id"))
    _record_fill(path, order, plan, fx, reason, row["score"])


def _enter(path: Path, broker: AlpacaPaperBroker, row: dict, settings: AutopilotSettings,
           usd_per_eur: Decimal, account: dict, held: dict) -> bool:
    symbol = row["symbol"]
    try:
        failure, price = _screen(broker, symbol, settings)
    except BrokerError as exc:
        failure, price = f"Alpaca check failed: {exc}", None
    if failure or price is None:
        recent = decisions(path, limit=1, symbol=symbol)
        if not recent or recent[0]["action"] != "skip" or recent[0]["reason"] != failure:
            _decision(path, symbol=symbol, action="skip", state="done", score=row["score"],
                      reason=failure or "no usable price", evidence=row["evidence"][:3])
        return False
    try:
        sized = risk.size_entry(price, usd_per_eur, account, settings, held)
    except BrokerError as exc:
        _decision(path, symbol=symbol, action="skip", state="done", score=row["score"],
                  reason=str(exc))
        return False
    qty, limit = sized["qty"], sized["limit_usd"]
    price_eur = float(price / usd_per_eur)
    strategy = StrategyInput(
        symbol=symbol, shares_owned=qty, entry_price=price_eur, current_price=price_eur,
        hard_floor_pct=settings.hard_floor_pct, trail_trigger_pct=settings.trail_trigger_pct,
        trail_distance_pct=settings.trail_distance_pct,
        ladder_step_pct=min(settings.hard_floor_pct * 2, 90), ladder_shares=qty, ladder_levels=1,
        tax=_tax_settings(settings),
    )
    headline = row["evidence"][0]["headline"] if row["evidence"] else "combined evidence"
    try:
        plan = activate_plan(path, strategy, origin="autopilot", reentry=False,
                             note=f"Autopilot opened this plan for a {qty}-share buy (score {row['score']:.0f}).")
    except BrokerError as exc:
        _decision(path, symbol=symbol, action="skip", state="done", score=row["score"], reason=str(exc))
        return False
    client_id = "guardrail-autopilot-buy-" + uuid4().hex[:16]
    reason = (f"IOC limit buy {qty} {symbol} up to ${limit} (EUR {sized['cost_eur']:,.2f} including estimated buy fee; "
              f"stop risk about EUR {sized['stop_risk_eur']:,.2f} before gaps): "
              f"score {row['score']:.0f} from {row['conviction']} source(s). Lead evidence: {headline}")
    # Durable intent before the external write, so a crash cannot double-buy.
    decision_id = _decision(path, symbol=symbol, action="buy", state="submitting", score=row["score"],
                            reason=reason, qty=qty, price_usd=str(limit), client_order_id=client_id,
                            plan_id=plan["id"], evidence=row["evidence"][:4])
    try:
        order = broker.submit({"symbol": symbol, "qty": str(qty), "side": "buy", "type": "limit",
                               "limit_price": str(limit), "time_in_force": "ioc", "client_order_id": client_id})
    except BrokerError as exc:
        if broker.order_by_client_id(client_id) is None:
            _update_decision(path, decision_id, state="uncertain" if exc.outcome_unknown else "failed", reason=f"{reason} | {exc}")
            if not exc.outcome_unknown:
                set_plan_active(path, plan["id"], False, status="autopilot_buy_failed",
                                message=f"Autopilot buy was rejected: {exc}")
        return False
    _update_decision(path, decision_id, state="submitted", order_id=order.get("id"))
    return True


@serialized
def run_cycle(path: Path, broker_factory=AlpacaPaperBroker, rate_provider=ecb_rate) -> None:
    init_db(path)
    current = state(path)
    plans = {plan["id"]: plan for plan in list_plans(path)}
    if not current["enabled"] and not _pending(path) and not any(p["active"] and p.get("origin") == "autopilot" for p in plans.values()):
        return
    settings = AutopilotSettings.model_validate(current["settings"])
    now = utc_now()
    _set_state(path, last_checked_at=now.isoformat())
    try:
        with broker_factory() as broker:
            try:
                fx = rate_provider()
                usd_per_eur = risk.checked_rate(fx)
            except BrokerError:
                fx, usd_per_eur = None, None
            had_pending = bool(_pending(path))
            _reconcile(path, broker, plans, fx)
            if had_pending:
                protect_positions(path, broker_factory=broker_factory)
            if not current["enabled"]:
                return  # Reconciliation still records fills while entry autopilot is paused.
            if not broker.clock().get("is_open"):
                _set_state(path, status="waiting_for_market", message="US market closed; no buys or exits until it opens.")
                return
            account = broker.account()
            if account.get("status") != "ACTIVE" or account.get("trading_blocked") or account.get("account_blocked"):
                raise BrokerError("The Alpaca paper account is not active for trading.", 409)
            if account.get("currency") != "USD":
                raise BrokerError("The autopilot expects a USD Alpaca paper account.", 409)
            if usd_per_eur is None:
                raise BrokerError("Fresh EUR/USD reference unavailable. New buys and evidence exits are blocked; protective plans remain independent.", 409)
            risk_blockers = risk.circuit(path, account, usd_per_eur, settings)
            unresolved = [item for item in _pending(path) if item["state"] in {"submitting", "uncertain"}]
            if unresolved:
                _set_state(path, status="uncertain_order", message="Order outcome unresolved. New entries blocked until broker reconciliation; inspect the decision log.")
                return
            last_scan = current.get("last_scan_at")
            if last_scan and (now - datetime.fromisoformat(last_scan)).total_seconds() < ENTRY_INTERVAL_SECONDS:
                if risk_blockers:
                    _set_state(path, status="risk_halted", message=" ".join(risk_blockers))
                return
            _set_state(path, last_scan_at=now.isoformat())
            scored = research.score_symbols(path, limit=400)
            by_symbol = {row["symbol"]: row for row in scored}
            context = _context(path, settings, True)
            if settings.exit_on_bearish_evidence:
                for symbol, plan in context["autopilot_plans"].items():
                    row = by_symbol.get(symbol)
                    if row and row["score"] < settings.exit_score:
                        # Stale/failed data is not a reason to close a position.
                        exit_sources = {**row, "sources": {key: abs(value) for key, value in row["sources"].items()}}
                        if not research.entry_source_blockers(path, exit_sources):
                            _exit(path, broker, plan, row, settings, fx)
                _reconcile(path, broker, {p["id"]: p for p in list_plans(path)}, fx)
                protect_positions(path, broker_factory=broker_factory)
                context = _context(path, settings, True)
            if risk_blockers:
                _set_state(path, status="risk_halted", message=" ".join(risk_blockers))
                return
            if _pending(path):
                _set_state(path, status="reconciling", message="Waiting for pending order outcomes before adding risk.")
                return
            context["source_blockers"] = {row["symbol"]: research.entry_source_blockers(path, row) for row in scored}
            candidates = [row for row in scored if classify(row, settings, context)[0] == "BUY"]
            if not candidates:
                reason = ("All position slots are in use." if context["capacity_left"] <= 0 else
                          "Daily buy limit reached." if context["buys_left_today"] <= 0 else
                          "No symbol clears every buy gate right now.")
                _set_state(path, status="scanning", message=reason)
                return
            held = risk.portfolio(broker, usd_per_eur)
            if len(held["symbols"]) >= settings.max_positions:
                _set_state(path, status="risk_halted", message="Account-wide holding/open-buy slots are full, including manual positions.")
                return
            for row in candidates[:5]:
                if _enter(path, broker, row, settings, usd_per_eur, account, held):
                    _reconcile(path, broker, {p["id"]: p for p in list_plans(path)}, fx)
                    # Fill-to-stop latency is reduced to this cycle, not the next
                    # 30s timer. A disconnect/gap can still prevent protection.
                    protect_positions(path, broker_factory=broker_factory)
                    _set_state(path, status="bought", message=f"Submitted a paper buy for {row['symbol']}.")
                    return  # At most one new position per scan spreads entries out.
                if _pending(path):
                    _set_state(path, status="uncertain_order", message="Buy outcome uncertain; no further entries until broker reconciliation.")
                    return
            _set_state(path, status="scanning", message="Candidates found, but none passed the price and liquidity checks.")
    except (BrokerError, ValueError, KeyError, ArithmeticError) as exc:
        _set_state(path, status="attention", message=str(exc))


def preview(path: Path, settings: AutopilotSettings, broker_factory=AlpacaPaperBroker,
            rate_provider=ecb_rate) -> dict:
    init_db(path)
    with broker_factory() as broker:
        account = broker.account()
        clock = broker.clock()
    if account.get("currency") != "USD":
        raise BrokerError("The autopilot expects a USD Alpaca paper account.", 409)
    if account.get("status") != "ACTIVE" or account.get("trading_blocked") or account.get("account_blocked"):
        raise BrokerError("The Alpaca paper account is not active for trading.", 409)
    rate = rate_provider()
    usd_per_eur = risk.checked_rate(rate)
    scored = research.score_symbols(path, limit=400)
    context = _context(path, settings, True)
    context["source_blockers"] = {row["symbol"]: research.entry_source_blockers(path, row) for row in scored}
    candidates = [row["symbol"] for row in scored if classify(row, settings, context)[0] == "BUY"]
    exposure_eur = min(settings.budget_eur_per_position * settings.max_positions, settings.max_total_exposure_eur)
    worst_case_eur = min(exposure_eur * Decimal(str(settings.hard_floor_pct)) / 100,
                         settings.max_risk_eur_per_position * settings.max_positions)
    return {
        "settings": json.loads(settings.model_dump_json()),
        "account_equity_usd": account.get("equity"), "buying_power_usd": account.get("buying_power"),
        "market_open_now": bool(clock.get("is_open")), "fx": rate,
        "budget_usd_per_position": decimal_text(settings.budget_eur_per_position * usd_per_eur),
        "max_exposure_eur": decimal_text(exposure_eur),
        "stop_loss_at_full_exposure_eur": decimal_text(worst_case_eur),
        "candidates_now": candidates[:10],
        "warnings": [
            "Paper account only. The autopilot places real orders at Alpaca's paper endpoint, with no further confirmation, every "
            f"{ENTRY_INTERVAL_SECONDS // 60} minutes while the US market is open, even when this browser is closed.",
            f"It buys at most {settings.max_new_per_day} new positions a day and holds at most {settings.max_positions}, "
            f"each up to EUR {settings.budget_eur_per_position}, in whole shares, with cash-only IOC limit orders; they may not fill.",
            f"Estimated risk per position is capped at EUR {settings.max_risk_eur_per_position} including entered fees. Account-wide holdings and pending buys count toward the EUR {settings.max_total_exposure_eur} exposure cap.",
            f"New entries stop after EUR {settings.max_daily_loss_eur} daily account-equity loss or {settings.max_drawdown_pct:g}% drawdown from observed equity high. External deposits/withdrawals and manual trades affect these guards. Re-confirming resets their baseline; daily loss resets on the next US date. Protective stops continue.",
            "Bearish-evidence exits require recorded EUR basis and a positive net estimate after fees and 26.375% tax. They use IOC sell limits; any unfilled remainder returns to protective stop management. FX estimates are not guaranteed execution rates.",
            f"Each position gets a protective stop {settings.hard_floor_pct:g}% below the fill. Gaps can fill a stop well below it; "
            f"at the stop, full exposure loses about EUR {decimal_text(worst_case_eur)} before fees and taxes.",
            "The signals are public, free and delayed: House reports can be up to 45 days old, insider filings up to 2 business days. "
            "They are evidence, not a forecast, and the weights are research-based priors, not a tested edge.",
            "Pausing the autopilot stops new buys and evidence exits. Existing positions keep their automatic stop plans until you pause those too.",
        ],
    }
