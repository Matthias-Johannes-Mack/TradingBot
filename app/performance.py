"""Persistent, estimated paper P&L from observed cumulative broker fills.

This is not a German tax ledger: FX is frozen at first observation rather than
execution, and no allowance or cross-trade loss offset is assumed. Broker order
snapshots are expanded into deltas so repeated polling never duplicates fills.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from app.tax import TaxSettings, cents, euro_text, exit_estimate

ZERO = Decimal("0")


@contextmanager
def _connect(path: Path):
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def init_db(path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS performance_orders (
            order_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, symbol TEXT NOT NULL,
            side TEXT NOT NULL, filled_qty TEXT NOT NULL, filled_notional_usd TEXT NOT NULL,
            filled_avg_price TEXT NOT NULL, first_observed_at TEXT NOT NULL,
            last_observed_at TEXT NOT NULL, fx_json TEXT, tax_json TEXT NOT NULL,
            reason TEXT NOT NULL, score TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS performance_fills (
            id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL,
            qty TEXT NOT NULL, notional_usd TEXT NOT NULL, at TEXT NOT NULL,
            FOREIGN KEY(order_id) REFERENCES performance_orders(order_id)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS performance_fills_order ON performance_fills(order_id)")


def _positive(value) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() and result > 0 else None


def _timestamp(value, fallback: str) -> str:
    try:
        timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            return fallback
        return timestamp.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        return fallback


def record_fill(
    path: Path, order: dict, *, plan_id: str, fx: dict | None,
    tax_settings: TaxSettings, reason: str = "", score: float | None = None,
) -> None:
    """Idempotently observe an order's cumulative fill; never place orders.

    FX/tax metadata (including missing FX) are immutable after the first fill.
    Decreasing cumulative quantities are stale snapshots and ignored. Same-qty
    price corrections amend the last observed delta, not the number of fills.
    """
    quantity = _positive(order.get("filled_qty"))
    price = _positive(order.get("filled_avg_price"))
    if quantity is None or price is None:
        return
    order_id = str(order.get("id") or "").strip()
    symbol = str(order.get("symbol") or "").strip().upper()
    side = order.get("side")
    if not order_id or not plan_id or not symbol or side not in {"buy", "sell"}:
        raise ValueError("A filled order requires id, plan_id, symbol and buy/sell side")
    init_db(path)
    observed_at = datetime.now(timezone.utc).isoformat()
    at = _timestamp(order.get("filled_at") or order.get("updated_at"), observed_at)
    notional = quantity * price
    with _connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT * FROM performance_orders WHERE order_id = ?", (order_id,)).fetchone()
        if previous:
            if (previous["plan_id"], previous["symbol"], previous["side"]) != (plan_id, symbol, side):
                raise ValueError("A recorded order cannot change plan, symbol or side")
            prior_qty = Decimal(previous["filled_qty"])
            prior_notional = Decimal(previous["filled_notional_usd"])
            if quantity < prior_qty:
                return
            delta_qty, delta_notional = quantity - prior_qty, notional - prior_notional
            if delta_qty == 0:
                if delta_notional == 0:
                    return
                last = db.execute("SELECT * FROM performance_fills WHERE order_id = ? ORDER BY id DESC LIMIT 1", (order_id,)).fetchone()
                corrected = Decimal(last["notional_usd"]) + delta_notional
                if corrected <= 0:
                    raise ValueError("Invalid cumulative average-price correction")
                db.execute("UPDATE performance_fills SET notional_usd = ? WHERE id = ?", (str(corrected), last["id"]))
            else:
                if delta_notional <= 0:
                    raise ValueError("Increasing fill quantity must increase cumulative notional")
                db.execute("INSERT INTO performance_fills(order_id, qty, notional_usd, at) VALUES (?, ?, ?, ?)",
                           (order_id, str(delta_qty), str(delta_notional), at))
            db.execute("UPDATE performance_orders SET filled_qty = ?, filled_notional_usd = ?, filled_avg_price = ?, last_observed_at = ? WHERE order_id = ?",
                       (str(quantity), str(notional), str(price), observed_at, order_id))
        else:
            db.execute("INSERT INTO performance_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (order_id, plan_id, symbol, side, str(quantity), str(notional), str(price), observed_at,
                        observed_at, json.dumps(fx) if fx is not None else None, tax_settings.model_dump_json(),
                        reason, str(score) if score is not None else None))
            db.execute("INSERT INTO performance_fills(order_id, qty, notional_usd, at) VALUES (?, ?, ?, ?)",
                       (order_id, str(quantity), str(notional), at))


def _calculate(path: Path) -> tuple[list[dict], dict, set[str]]:
    init_db(path)
    with _connect(path) as db:
        orders = {row["order_id"]: dict(row) for row in db.execute("SELECT * FROM performance_orders")}
        fills = list(db.execute("SELECT * FROM performance_fills ORDER BY at, id"))
    lots = defaultdict(deque)
    sales = {}
    excluded = set()
    for order in orders.values():
        fx = json.loads(order["fx_json"]) if order["fx_json"] else {}
        order["rate"] = _positive(fx.get("usd_per_eur"))
        order["settings"] = TaxSettings.model_validate_json(order["tax_json"])
        order["quantity"] = Decimal(order["filled_qty"])
        if order["rate"] is None:
            excluded.add(order["order_id"])
    for fill in fills:
        order = orders[fill["order_id"]]
        key = (order["plan_id"], order["symbol"])
        quantity = Decimal(fill["qty"])
        rate = order["rate"]
        if order["side"] == "buy":
            lots[key].append({
                "qty": quantity,
                "price": Decimal(fill["notional_usd"]) / quantity / rate if rate else None,
                "fee": order["settings"].buy_fee_eur / order["quantity"],
            })
            continue
        sale = sales.setdefault(order["order_id"], {
            "symbol": order["symbol"], "plan_id": order["plan_id"], "order_id": order["order_id"],
            "quantity": ZERO, "proceeds": ZERO, "basis": ZERO, "buy_fee": ZERO,
            "sell_fee": order["settings"].sell_fee_eur, "settings": order["settings"],
            "exit_at": fill["at"], "valid": True, "reason": order["reason"], "score": order["score"],
        })
        sale["quantity"] += quantity
        sale["exit_at"] = max(sale["exit_at"], fill["at"])
        if rate:
            sale["proceeds"] += Decimal(fill["notional_usd"]) / rate
        else:
            sale["valid"] = False
        left = quantity
        # Consume even unpriceable lots: unknown purchases must never be skipped
        # in favour of known, more favourable acquisition costs.
        while left > 0 and lots[key]:
            lot = lots[key][0]
            taken = min(left, lot["qty"])
            if lot["price"] is None:
                sale["valid"] = False
            else:
                sale["basis"] += taken * lot["price"]
                sale["buy_fee"] += taken * lot["fee"]
            left -= taken
            lot["qty"] -= taken
            if lot["qty"] == 0:
                lots[key].popleft()
        if left > 0:
            sale["valid"] = False
        if not sale["valid"]:
            excluded.add(order["order_id"])
    trades = []
    for sale in sales.values():
        if not sale["valid"]:
            continue
        # Aggregate all FIFO lots within this one sell order before estimating
        # tax. Never reuse a user's annual allowance across independent trades.
        settings = sale["settings"].model_copy(update={"remaining_allowance_eur": ZERO})
        estimate = exit_estimate(
            basis_total_eur=sale["basis"] + sale["buy_fee"],
            sale_price_eur=sale["proceeds"], quantity=1, settings=settings,
        )
        gross = cents(sale["proceeds"] - sale["basis"])
        fees = cents(sale["buy_fee"] + sale["sell_fee"])
        tax = Decimal(estimate["total_tax_eur"])
        trades.append({
            "symbol": sale["symbol"], "plan_id": sale["plan_id"], "order_id": sale["order_id"],
            "qty": str(sale["quantity"]), "gross_eur": gross, "fees_eur": fees,
            "tax_eur": tax, "net_eur": gross - fees - tax, "exit_at": sale["exit_at"],
            "reason": sale["reason"], "score": sale["score"],
        })
    trades.sort(key=lambda item: (item["exit_at"], item["order_id"]))
    return trades, lots, excluded


def basis_for_plan(path: Path, plan_id: str) -> dict | None:
    """Remaining observed FIFO basis including allocated buy fees, if known.

    This is still an observation-FX estimate, never an actual tax cost basis.
    A plan must contain one remaining symbol; otherwise callers must not infer
    a combined per-share cost from different securities.
    """
    _, all_lots, _ = _calculate(path)
    selected = [(symbol, lots) for (owner, symbol), lots in all_lots.items() if owner == plan_id and lots]
    if len(selected) != 1:
        return None
    symbol, lots = selected[0]
    if any(lot["price"] is None for lot in lots):
        return None
    quantity = sum((lot["qty"] for lot in lots), ZERO)
    basis = sum((lot["qty"] * (lot["price"] + lot["fee"]) for lot in lots), ZERO)
    return {"symbol": symbol, "remaining_qty": str(quantity), "basis_eur": str(basis), "estimated": True}


def closed_between(path: Path, start: datetime, end: datetime) -> tuple[list[dict], int]:
    """Every closed trade whose exit lies in [start, end), oldest first, without summary()'s 50-trade limit.

    A sell order filled in several parts counts once, at its last observed fill.
    The second value is the number of sells in that window whose result is
    unknown (missing FX or purchase basis), so callers never read them as zero.
    """
    def inside(at: str) -> bool:
        return start <= datetime.fromisoformat(at) < end

    trades, _, excluded = _calculate(path)
    with _connect(path) as db:
        last_sells = db.execute("""SELECT o.order_id, MAX(f.at) AS at FROM performance_orders o
            JOIN performance_fills f ON f.order_id = o.order_id WHERE o.side = 'sell' GROUP BY o.order_id""").fetchall()
    unknown = sum(1 for row in last_sells if row["order_id"] in excluded and inside(row["at"]))
    return [trade for trade in trades if inside(trade["exit_at"])], unknown


def summary(path: Path) -> dict:
    trades, _, excluded = _calculate(path)
    totals = {key: sum((trade[key] for trade in trades), ZERO) for key in ("gross_eur", "fees_eur", "tax_eur", "net_eur")}
    winners = [trade["net_eur"] for trade in trades if trade["net_eur"] > 0]
    losses = [-trade["net_eur"] for trade in trades if trade["net_eur"] < 0]
    count = len(trades)
    cumulative = high = drawdown = ZERO
    series = []
    for trade in trades:
        cumulative += trade["net_eur"]
        high = max(high, cumulative)
        drawdown = max(drawdown, high - cumulative)
        series.append({"at": trade["exit_at"], "net_eur": euro_text(cumulative)})
    return {
        **{key: euro_text(value) for key, value in totals.items()},
        "closed_trades": count,
        "win_rate_pct": euro_text(Decimal(len(winners)) / count * 100) if count else None,
        "profit_factor": euro_text(sum(winners, ZERO) / sum(losses, ZERO)) if losses else None,
        "expectancy_eur": euro_text(totals["net_eur"] / count) if count else None,
        "max_drawdown_eur": euro_text(drawdown), "excluded_fills": len(excluded),
        "series": series,
        "trades": [{**trade, **{key: euro_text(trade[key]) for key in totals}} for trade in reversed(trades[-50:])],
        "assessment": "No proven trading edge. " + (
            "No complete, priceable paper exits have been observed." if not count else
            "Observed net paper P&L is positive; this does not establish future profitability." if totals["net_eur"] > 0 else
            "Observed net paper P&L is not positive; do not infer profitability."
        ),
        "limitations": [
            "Paper fills only; no actual money earned. Open-position gains/losses are not included.",
            "EUR conversion uses each order's first-observed ECB rate, not actual execution FX. Missing FX or FIFO basis excludes the affected order.",
            "FIFO is confined to each plan and symbol, not the investor's complete taxable portfolio. Imported historical holdings are not invented.",
            "Fees are configured estimates per filled order; partial closes receive a proportional purchase-fee allocation. Later partial fills can revise earlier estimates.",
            "Tax is estimated per sale using its first-observed settings (26.375% by default); no annual allowance or cross-trade loss offset is claimed. This is not tax accounting.",
            "Partial executions are reconstructed from cumulative broker snapshots, not an execution-level feed. Closed trades count sell orders with observed filled quantity, including partial sells.",
            "Drawdown is realized-only, not mark-to-market portfolio drawdown. No-loss profit factor is unavailable, not infinite evidence of an edge.",
        ],
    }
