from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

from ..db.repo import get_open_positions, settled_positions
from ..polymarket.types import PmBalance
from ..risk.circuit_breaker import take_snapshot
from ..utils.bot_config import num_setting
from ..utils.env import has_trading_keys


@dataclass
class Bankroll:
    available: float
    source: Literal["live", "paper", "hypothetical"]
    balance: PmBalance | None = None


def paper_balance(db: sqlite3.Connection) -> PmBalance:
    """Paper account: starting bankroll + realized paper P&L − capital in open paper positions."""
    start = num_setting("paper.bankroll")
    open_ = get_open_positions(db, True)
    realized_closed = db.execute(
        "SELECT COALESCE(SUM(realized_pnl), 0) FROM positions WHERE paper = 1 AND status = 'closed'"
    ).fetchone()[0]
    realized_settled = sum(p["realized_pnl"] or 0 for p in settled_positions(db, True))
    realized_open = sum(p["realized_pnl"] or 0 for p in open_)
    exposure = sum(p["shares"] * p["avg_price"] for p in open_)
    cash = start + realized_closed + realized_settled + realized_open - exposure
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
        return Bankroll(max(0.0, b.cash), "paper", b)
    if not has_trading_keys():
        return Bankroll(num_setting("paper.bankroll"), "hypothetical")
    from ..polymarket.trading import fetch_balance

    b = fetch_balance()
    take_snapshot(
        db, b
    )  # keeps drawdown/daily-loss inputs fresh for the gate and circuit breaker
    return Bankroll(max(0.0, b.cash), "live", b)
