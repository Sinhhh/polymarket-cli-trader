from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict

from ..cli.parse_args import ParsedArgs
from ..db.repo import get_latest_snapshot, get_open_positions
from ..eval.calibration import compute_calibration
from ..polymarket.public import fetch_order_book, list_wallet_positions
from ..polymarket.trading import account_wallet
from ..risk.circuit_breaker import check_circuit_breaker
from ..risk.mandate import mandate_status
from ..trading.bankroll import get_bankroll
from ..utils.env import has_trading_keys
from ..utils.fmt import (
    Column,
    c,
    fmt_pct,
    fmt_price,
    fmt_signed_usd,
    fmt_usd,
    format_table,
)
from .types import CommandResult


def _f3(v: float | None) -> str:
    return "--" if v is None else f"{v:.3f}"


def handle_portfolio(
    a: ParsedArgs, db: sqlite3.Connection, paper: bool
) -> CommandResult:
    """The portfolio, plus one line on the paper runtime once it has run."""
    from .run import status_line

    res = _portfolio(a, db, paper)
    line = status_line(db)
    if line:
        res.human = f"{res.human}\n\n{line}"
    return res


def _portfolio(a: ParsedArgs, db: sqlite3.Connection, paper: bool) -> CommandResult:
    if paper:
        return _paper_portfolio(db, a)
    if not has_trading_keys():
        return CommandResult(
            {"configured": False},
            "No wallet configured. Run `pmbot init` to add your Polymarket key, or use `portfolio --paper` for the paper account.",
        )
    bankroll = get_bankroll(db, False)
    wallet = account_wallet()
    positions = list_wallet_positions(wallet)
    snap = get_latest_snapshot(db, "live")
    cb = check_circuit_breaker(db, "live")
    local = {p["asset_id"]: p for p in get_open_positions(db, False)}
    b = bankroll.balance
    assert b is not None

    def model_at_entry(asset_id: str) -> float | None:
        p = local.get(asset_id)
        return p["model_prob_at_entry"] if p else None

    lines = [
        c.bold(f"Portfolio — {wallet}"),
        "",
        (
            format_table(
                [
                    Column("Market", max_width=46),
                    Column("Side"),
                    Column("Shares", "right"),
                    Column("Entry", "right"),
                    Column("Now", "right"),
                    Column("Value", "right"),
                    Column("P&L", "right"),
                    Column("Model@entry", "right"),
                ],
                [
                    [
                        p.title,
                        p.outcome,
                        f"{p.size:.2f}",
                        fmt_price(p.avg_price),
                        fmt_price(p.current_price),
                        fmt_usd(p.current_value),
                        fmt_signed_usd(p.unrealized_pnl),
                        fmt_pct(model_at_entry(p.asset_id)),
                    ]
                    for p in positions
                ],
            )
            if positions
            else "No open positions."
        ),
        "",
        f"Cash: {fmt_usd(b.cash)} · Positions: {fmt_usd(b.positions_value)} · Portfolio: {fmt_usd(b.portfolio_value)} · Open: {len(positions)}",
        (
            f"Drawdown: {fmt_pct(snap['drawdown_current'], 1)} (max {fmt_pct(snap['drawdown_max'], 1)}) · 24h P&L: {fmt_signed_usd(snap['daily_pnl'])}"
            if snap
            else ""
        ),
        c.red(f"Circuit breaker ACTIVE: {cb.reason}") if cb.active else "",
        (
            c.yellow(
                "Some positions are redeemable — redeem them on polymarket.com to collect."
            )
            if any(p.redeemable for p in positions)
            else ""
        ),
    ]
    if a.verbose:
        cal = compute_calibration(db, False)
        lines += [
            "",
            f"Performance: {cal.n} settled · realized {fmt_signed_usd(cal.realized_pnl)} · Brier model {_f3(cal.brier_model)} vs market {_f3(cal.brier_market)}",
        ]
    lines.append(c.dim(f"Mandate: {json.dumps(mandate_status(db))}"))
    data = {
        "wallet": wallet,
        "balance": asdict(b),
        "positions": [asdict(p) for p in positions],
        "snapshot": snap,
        "circuit_breaker": asdict(cb),
    }
    return CommandResult(data, "\n".join(x for x in lines if x != ""))


def _paper_portfolio(db: sqlite3.Connection, a: ParsedArgs) -> CommandResult:
    bankroll = get_bankroll(db, True)
    rows = []
    for p in get_open_positions(db, True):
        try:
            book = fetch_order_book(p["asset_id"])
            now = (
                book.best_bid
                if book.best_bid is not None
                else book.mid if book.mid is not None else p["avg_price"]
            )  # mark at what we could sell for
        except Exception:  # noqa: BLE001
            now = p["avg_price"]
        rows.append(
            {
                **p,
                "now": now,
                "value": p["shares"] * now,
                "pnl": p["shares"] * (now - p["avg_price"]),
            }
        )
    b = bankroll.balance
    assert b is not None
    equity = None if bankroll.problem else b.portfolio_value
    cal = compute_calibration(db, True)
    lines = [
        c.bold("Paper portfolio"),
        "",
        (
            format_table(
                [
                    Column("Market", max_width=46),
                    Column("Side"),
                    Column("Shares", "right"),
                    Column("Entry", "right"),
                    Column("Now", "right"),
                    Column("P&L", "right"),
                    Column("Model", "right"),
                ],
                [
                    [
                        r["question"] or r["slug"] or r["market_id"],
                        r["side"].upper(),
                        f"{r['shares']:.2f}",
                        fmt_price(r["avg_price"]),
                        fmt_price(r["now"]),
                        fmt_signed_usd(r["pnl"]),
                        fmt_pct(r["model_prob_at_entry"]),
                    ]
                    for r in rows
                ],
            )
            if rows
            else "No open paper positions."
        ),
        "",
        f"Cash: {fmt_usd(b.cash)} · Positions (sold into the bids, net of fees): {fmt_usd(b.positions_value) if equity is not None else 'unknown'} · Equity: {fmt_usd(equity) if equity is not None else 'unknown'} · Settled: {cal.n} (realized {fmt_signed_usd(cal.realized_pnl)})",
        (
            c.yellow(f"⚠ {bankroll.problem}: no paper BUY until it is known")
            if bankroll.problem
            else ""
        ),
        (
            f"Brier model {_f3(cal.brier_model)} vs market {_f3(cal.brier_market)} · skill {fmt_pct(cal.skill, 1) if cal.skill is not None else '--'}"
            if a.verbose and cal.n
            else ""
        ),
    ]
    return CommandResult(
        {
            "balance": asdict(b),
            "equity": equity,
            "problem": bankroll.problem,
            "positions": rows,
            "calibration": asdict(cal),
        },
        "\n".join(x for x in lines if x != ""),
    )
