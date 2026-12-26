"""Circuit breaker: daily P&L and drawdown limits, read from the risk snapshot of
ONE account. Paper and live snapshots never stand in for each other.

A snapshot older than `risk.max_snapshot_age_seconds` does not approve a BUY:
execute_order() takes a fresh snapshot right before it checks, and if that is
not possible (the live balance cannot be fetched) the breaker fails closed."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from ..db import now_sec
from ..db.repo import (
    DAY_START,
    SnapshotMode,
    baseline_snapshot,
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
    mode: SnapshotMode = "live"
    snapshot_at: int | None = None


def check_circuit_breaker(
    db: sqlite3.Connection, mode: SnapshotMode, *, require_fresh: bool = False
) -> CircuitBreakerStatus:
    """Reads the latest snapshot of `mode` only — never calls the network.

    With require_fresh (the order path), a missing snapshot or one older than
    `risk.max_snapshot_age_seconds` trips the breaker: stale state never
    approves new exposure."""
    s = get_latest_snapshot(db, mode)
    if not s:
        if require_fresh:
            return CircuitBreakerStatus(
                True, f"No {mode} risk snapshot: account state is unknown", mode
            )
        return CircuitBreakerStatus(False, mode=mode)
    ts = int(s["timestamp"])
    if require_fresh:
        max_age = num_setting("risk.max_snapshot_age_seconds")
        age = now_sec() - ts
        if age > max_age:
            return CircuitBreakerStatus(
                True,
                f"The {mode} risk snapshot is {age}s old (max {max_age:g}s): account state is stale",
                mode,
                ts,
            )
    daily_limit = num_setting("risk.daily_loss_limit")
    max_dd = num_setting("risk.max_drawdown")
    if s["daily_pnl"] is not None and s["daily_pnl"] < -daily_limit:
        return CircuitBreakerStatus(
            True,
            f"Daily P&L ${s['daily_pnl']:.2f} beyond loss limit -${daily_limit:.2f}",
            mode,
            ts,
        )
    if s["drawdown_current"] is not None and s["drawdown_current"] >= max_dd:
        return CircuitBreakerStatus(
            True,
            f"Drawdown {s['drawdown_current'] * 100:.1f}% >= max {max_dd * 100:.0f}%",
            mode,
            ts,
        )
    return CircuitBreakerStatus(False, mode=mode, snapshot_at=ts)


def paper_epoch_start(db: sqlite3.Connection) -> int:
    """The id of the last paper snapshot of the previous paper account (0: none).
    Changing `paper.bankroll` starts a new paper account: its high-water mark and
    daily P&L must not be measured against snapshots of the old one."""
    bankroll = str(num_setting("paper.bankroll"))
    rows = dict(
        db.execute(
            "SELECT key, value FROM meta"
            " WHERE key IN ('paper_epoch_bankroll', 'paper_epoch_after_id')"
        ).fetchall()
    )
    if rows.get("paper_epoch_bankroll") == bankroll and "paper_epoch_after_id" in rows:
        return int(rows["paper_epoch_after_id"])
    last = db.execute(
        "SELECT COALESCE(MAX(id), 0) FROM risk_snapshots WHERE mode = 'paper'"
    ).fetchone()[0]
    # The first epoch starts at 0: snapshots from before this was tracked were
    # taken with the bankroll that is set now.
    after_id = int(last) if "paper_epoch_bankroll" in rows else 0
    db.executemany(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        [("paper_epoch_bankroll", bankroll), ("paper_epoch_after_id", str(after_id))],
    )
    return after_id


def restart_paper_marks(db: sqlite3.Connection) -> None:
    """Measure the paper account's high-water mark and daily P&L from now on. Only
    the start of an evidence epoch does this, in its own transaction."""
    last = db.execute(
        "SELECT COALESCE(MAX(id), 0) FROM risk_snapshots WHERE mode = 'paper'"
    ).fetchone()[0]
    for key, value in (
        ("paper_epoch_bankroll", str(num_setting("paper.bankroll"))),
        ("paper_epoch_after_id", str(last)),
        (DAY_START, str(now_sec())),
    ):
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
        )


def take_snapshot(
    db: sqlite3.Connection,
    b: PmBalance,
    mode: SnapshotMode,
    *,
    fee_incomplete: bool = False,
) -> dict[str, Any]:
    """Record a snapshot of one account: drawdown is measured from that account's
    high-water mark. Daily P&L: paper, see baseline_snapshot; live, against its
    earliest snapshot in the last 24h.
    Both only count snapshots of the current paper epoch (see paper_epoch_start)."""
    epoch = paper_epoch_start(db) if mode == "paper" else 0
    hwm = max(b.portfolio_value, max_portfolio_value(db, mode, epoch) or 0)
    if mode == "paper":
        base = baseline_snapshot(db, now_sec(), mode, epoch)
        first = base["portfolio_value"] if base else None
    else:
        window = snapshots_since(db, now_sec() - 86_400, mode, epoch)
        first = window[0]["portfolio_value"] if window else None
    daily_pnl = b.portfolio_value - first if first is not None else 0.0
    dd_current = (hwm - b.portfolio_value) / hwm if hwm > 0 else 0.0
    prev = get_latest_snapshot(db, mode)
    if prev is not None and int(prev["id"]) <= epoch:
        prev = None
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
        "mode": mode,
        "valuation": "bids" if mode == "paper" else None,
        "fee_incomplete": int(fee_incomplete) if mode == "paper" else None,
    }
    snap_id = insert_risk_snapshot(db, snap)
    status = check_circuit_breaker(db, mode)
    if status.active:
        db.execute(
            "UPDATE risk_snapshots SET circuit_breaker_on = 1 WHERE id = ?", (snap_id,)
        )
    return {**snap, "id": snap_id, "circuit_breaker_on": 1 if status.active else 0}
