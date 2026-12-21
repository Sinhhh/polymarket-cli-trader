from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Literal

from ..cli.parse_args import ArgError, ParsedArgs, parse_trade_args
from ..db.repo import audit, recent_trades
from ..polymarket.normalize import market_probability
from ..polymarket.public import resolve_market
from ..polymarket.trading import cancel_all_orders, cancel_order, list_open_orders
from ..research import latest_report
from ..trading.orders import OrderOutcome, OrderRequest, execute_order
from ..utils.env import has_trading_keys
from ..utils.fmt import Column, c, fmt_price, fmt_signed_usd, format_table
from .types import CommandResult


@dataclass
class TradePreview:
    description: str
    run: Callable[[], OrderOutcome]


def prepare_trade(a: ParsedArgs, db: sqlite3.Connection, paper: bool) -> TradePreview:
    """Build (but do not run) a buy/sell so the dispatcher can confirm first."""
    action: Literal["buy", "sell"] = "sell" if a.command == "sell" else "buy"
    t = parse_trade_args(a)
    market = resolve_market(t.ref)
    report = latest_report(db, market.id)
    slippage = a.slippage if a.slippage is not None else 0.02
    how = (
        f"limit {fmt_price(t.price)}"
        if t.price is not None
        else f"market (slippage cap {fmt_price(slippage)})"
    )
    mode = c.yellow("[PAPER] ") if paper else c.red("[LIVE] ")
    req = OrderRequest(
        market=market,
        side=t.side,
        action=action,
        shares=t.shares,
        paper=paper,
        source="cli",
        limit_price=t.price,
        slippage=slippage,
        model_prob=report.probability_yes if report else None,
        market_prob=market_probability(market),
    )
    return TradePreview(
        f"{mode}{action.upper()} {t.shares:g} {t.side.upper()} — {market.question} — {how}",
        lambda: execute_order(db, req),
    )


def render_order(o: OrderOutcome) -> str:
    lines = [f"{c.green('✓')} {o.message}"]
    if o.order_id:
        lines.append(f"  Order ID: {o.order_id}")
    if o.fee_source != "none":
        lines.append(f"  Fee: {fee_text(o.fee, o.fee_source)}")
    if o.realized_pnl is not None:
        lines.append(f"  Realized P&L: {fmt_signed_usd(o.realized_pnl)} before fees")
    return "\n".join(lines)


def fee_text(fee: float | None, source: str) -> str:
    """'$0.0350 (estimated)', or 'unknown' — never a silent $0."""
    if source == "unknown":
        return "unknown" if fee is None else f"${fee:.4f} known + unknown part"
    return f"${fee or 0:.4f} ({source})"


def handle_cancel(a: ParsedArgs, db: sqlite3.Connection, paper: bool) -> CommandResult:
    if a.all:
        if a.positionals:
            raise ArgError("Usage: cancel <order-id>   or   cancel --all")
        # Paper orders never rest. Only an explicit --paper (or no wallet) skips
        # the exchange: with live opt-in, a bare `cancel --all` after `kill`
        # defaults to paper, and must still cancel the resting live orders.
        if a.paper is True or (paper and not has_trading_keys()):
            return CommandResult(
                {"canceled": []},
                "Paper orders never rest: there is nothing to cancel.",
            )
        canceled = cancel_all_orders()
        audit(db, "CANCEL_ALL", None, {"canceled": canceled})
        human = (
            f"{c.green('✓')} Canceled {len(canceled)} order(s). "
            "Run `pmbot sync` to record any fills they had before the cancel."
            if canceled
            else "No open orders to cancel."
        )
        return CommandResult({"canceled": canceled}, human)
    if not a.positionals:
        raise ArgError("Usage: cancel <order-id>   or   cancel --all")
    oid = a.positionals[0]
    canceled = cancel_order(oid)
    human = (
        f"{c.green('✓')} Canceled {', '.join(canceled)}"
        if canceled
        else f"Nothing canceled (order {oid} not open?)"
    )
    return CommandResult({"canceled": canceled}, human)


def handle_orders() -> CommandResult:
    orders = list_open_orders()
    human = (
        format_table(
            [
                Column("Order ID", max_width=18),
                Column("Side"),
                Column("Outcome"),
                Column("Price", "right"),
                Column("Size", "right"),
                Column("Filled", "right"),
                Column("Status"),
            ],
            [
                [
                    o.id,
                    o.side,
                    o.outcome,
                    fmt_price(o.price),
                    f"{o.size:.2f}",
                    f"{o.filled:.2f}",
                    o.status,
                ]
                for o in orders
            ],
        )
        if orders
        else "No open orders."
    )
    return CommandResult([asdict(o) for o in orders], human)


def handle_trades(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    rows = recent_trades(db, a.limit or 20, a.paper)

    def pnl(v: float | None) -> str:
        return "" if v is None else f"{'+' if v >= 0 else ''}${v:.2f}"

    human = (
        format_table(
            [
                Column("When"),
                Column("Mode"),
                Column("Action"),
                Column("Market", max_width=44),
                Column("Shares", "right"),
                Column("Price", "right"),
                Column("Status"),
                Column("Fee", "right"),
                Column("P&L gross", "right"),
            ],
            [
                [
                    time.strftime("%Y-%m-%d %H:%M", time.gmtime(t["timestamp"])),
                    "paper" if t["paper"] else "live",
                    f"{t['action']} {t['side']}",
                    t["question"] or t["slug"] or t["market_id"],
                    f"{t['shares']:.2f}",
                    fmt_price(t["price"]),
                    t["status"],
                    "?" if t["fee"] is None else f"${t['fee']:.4f}",
                    pnl(t["realized_pnl"]),
                ]
                for t in rows
            ],
        )
        if rows
        else "No trades yet."
    )
    return CommandResult(rows, human)
