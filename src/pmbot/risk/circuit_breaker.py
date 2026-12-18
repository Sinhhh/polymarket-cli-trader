from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from ..db import now_sec
from ..db.repo import (
    get_latest_snapshot,
    insert_risk_snapshot,
    max_portfolio_value,
    snapshots_since,
)
from ..polymarket.types import PmBalance
from ..utils.bot_config import num_setting


@dataclass
class CircuitBreakerStatus:
    active: bool
    reason: str | None = None


def check_circuit_breaker(db: sqlite3.Connection) -> CircuitBreakerStatus:
    """Reads the latest snapshot only — never calls the network."""
    s = get_latest_snapshot(db)
    if not s:
        return CircuitBreakerStatus(False)
    daily_limit = num_setting("risk.daily_loss_limit")
    max_dd = num_setting("risk.max_drawdown")
    if s["daily_pnl"] is not None and s["daily_pnl"] < -daily_limit:
        return CircuitBreakerStatus(
            True,
            f"Daily P&L ${s['daily_pnl']:.2f} beyond loss limit -${daily_limit:.2f}",
        )
    if s["drawdown_current"] is not None and s["drawdown_current"] >= max_dd:
        return CircuitBreakerStatus(
            True,
            f"Drawdown {s['drawdown_current'] * 100:.1f}% >= max {max_dd * 100:.0f}%",
        )
    return CircuitBreakerStatus(False)


def take_snapshot(db: sqlite3.Connection, b: PmBalance) -> dict[str, Any]:
    """Record a snapshot from a live balance: drawdown is measured from the
    portfolio high-water mark across all snapshots; daily P&L against the
    earliest snapshot in the last 24h."""
    hwm = max(b.portfolio_value, max_portfolio_value(db) or 0)
    window = snapshots_since(db, now_sec() - 86_400)
    first = window[0]["portfolio_value"] if window else None
    daily_pnl = b.portfolio_value - first if first is not None else 0.0
    dd_current = (hwm - b.portfolio_value) / hwm if hwm > 0 else 0.0
    prev = get_latest_snapshot(db)
    snap: dict[str, Any] = {
        "timestamp": now_sec(),
        "cash_balance": b.cash,
        "portfolio_value": b.portfolio_value,
        "open_exposure": b.open_exposure,
        "available_bankroll": max(0.0, b.cash),
        "daily_pnl": daily_pnl,
        "drawdown_current": dd_current,
        "drawdown_max": max(dd_current, (prev or {}).get("drawdown_max") or 0),
        "positions_count": b.open_positions,
        "circuit_breaker_on": 0,
    }
    insert_risk_snapshot(db, snap)
    status = check_circuit_breaker(db)
    if status.active:
        db.execute(
            "UPDATE risk_snapshots SET circuit_breaker_on = 1 WHERE id = (SELECT MAX(id) FROM risk_snapshots)"
        )
    return {**snap, "circuit_breaker_on": 1 if status.active else 0}
