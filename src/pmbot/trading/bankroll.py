from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from typing import Literal

from ..db.repo import (
    AccountUnknownError,
    fees_paid_since,
    get_open_positions,
    settled_positions,
)
from ..polymarket.types import PmBalance
from ..risk.circuit_breaker import take_snapshot
from ..utils.bot_config import num_setting
from ..utils.env import has_trading_keys
from .valuation import value_positions


@dataclass
class Bankroll:
    available: float
    source: Literal["live", "paper", "hypothetical"]
    balance: PmBalance | None = None
    # Paper only: why the account has no value now. `balance` then holds the
    # positions at cost, no snapshot was written, and BUYs are refused.
    problem: str | None = None


def paper_balance(db: sqlite3.Connection) -> PmBalance:
    """Paper cash: starting bankroll + realized paper P&L − fees paid − capital in
    open paper positions. No network: the positions are at cost here, and
    get_bankroll values them."""
    start = num_setting("paper.bankroll")
    open_ = get_open_positions(db, True)
    realized_closed = db.execute(
        "SELECT COALESCE(SUM(realized_pnl), 0) FROM positions WHERE paper = 1 AND status = 'closed'"
    ).fetchone()[0]
    realized_settled = sum(p["realized_pnl"] or 0 for p in settled_positions(db, True))
    realized_open = sum(p["realized_pnl"] or 0 for p in open_)
    exposure = sum(p["shares"] * p["avg_price"] for p in open_)
    fees = fees_paid_since(db, 0, True).total
    cash = start + realized_closed + realized_settled + realized_open - fees - exposure
    return PmBalance(
        cash=cash,
        positions_value=exposure,
        open_exposure=exposure,
        portfolio_value=cash + exposure,
        open_positions=len(open_),
    )


def get_bankroll(db: sqlite3.Connection, paper: bool) -> Bankroll:
    if paper:
        b = paper_balance(db)
        v = value_positions(db)
        if v.value is None:
            return Bankroll(max(0.0, b.cash), "paper", b, v.problem)
        b = replace(b, positions_value=v.value, portfolio_value=b.cash + v.value)
        # The paper account has its own drawdown / daily P&L history: never the live one.
        try:
            snap = take_snapshot(db, b, "paper", fee_incomplete=v.fee_incomplete)
        except AccountUnknownError as e:
            return Bankroll(max(0.0, b.cash), "paper", b, str(e))
        db.executemany(
            "UPDATE position_marks SET snapshot_id = ? WHERE id = ? AND snapshot_id IS NULL",
            [(snap["id"], i) for i in v.mark_ids],
        )
        return Bankroll(max(0.0, b.cash), "paper", b)
    if not has_trading_keys():
        return Bankroll(num_setting("paper.bankroll"), "hypothetical")
    from ..polymarket.trading import fetch_balance

    b = fetch_balance()
    take_snapshot(
        db, b, "live"
    )  # keeps drawdown/daily-loss inputs fresh for the gate and circuit breaker
    return Bankroll(max(0.0, b.cash), "live", b)


def refresh_risk_snapshot(db: sqlite3.Connection, paper: bool) -> Bankroll:
    """Write a fresh risk snapshot for the account an order is about to use.
    Live needs a wallet: without one there is no live account state to judge."""
    if not paper and not has_trading_keys():
        raise RuntimeError("no live wallet is configured")
    b = get_bankroll(db, paper)
    if b.problem:
        raise AccountUnknownError(b.problem)
    return b
