"""Settlement sync: find markets we hold (locally) or have scored that have
resolved, then settle positions and label edge history with the outcome. This
feeds calibration and the backtest."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ..db.repo import (
    audit,
    get_open_positions,
    mark_edges_resolved,
    settle_position,
    unresolved_edge_markets,
)
from ..history.events import record_resolution
from ..history.store import history_enabled
from ..polymarket.public import fetch_markets_by_ids
from ..polymarket.types import PmMarket


def resolved_yes(m: PmMarket) -> bool | None:
    """A market counts as resolved once it is closed and its outcome prices have
    snapped to 1/0. True if YES won, False if NO won, None otherwise."""
    if not m.closed:
        return None
    y, n = m.yes.price, m.no.price
    if y is not None and y >= 0.99 and (n is None or n <= 0.01):
        return True
    if y is not None and y <= 0.01 and (n is None or n >= 0.99):
        return False
    return None


def _fetch_closed(ids: list[str]) -> list[PmMarket]:
    res = fetch_markets_by_ids(ids, closed=True)
    if res.error:
        raise RuntimeError(f"Could not fetch markets: {res.error}")
    return list(res.markets.values())


@dataclass
class SettleSummary:
    checked: int
    positions_settled: int = 0
    edges_resolved: int = 0
    realized_pnl: float = 0.0  # net of the settled positions' known fees
    fees: float = 0.0
    fees_unknown: int = 0  # settled positions with fills of unknown fee
    # Verified outcomes recorded as RESOLUTION events (history), and outcomes
    # seen only through closed-market prices, which are not recorded.
    resolutions_recorded: int = 0
    resolutions_unverified: int = 0


def _forecast_markets_without_resolution(db: sqlite3.Connection) -> list[str]:
    """Markets pmbot has forecast whose outcome is not yet recorded, so outcomes
    get collected even where pmbot holds no position."""
    rows = db.execute(
        """SELECT DISTINCT market_id FROM research_reports
           WHERE market_id NOT IN (SELECT market_id FROM audit_log
                                   WHERE type = 'RESOLUTION' AND market_id IS NOT NULL)"""
    ).fetchall()
    return sorted(str(r[0]) for r in rows)


def sync_settlements(db: sqlite3.Connection) -> SettleSummary:
    open_ = get_open_positions(db)
    edge_markets = {e["market_id"] for e in unresolved_edge_markets(db)}
    record = history_enabled()
    forecast_ids = _forecast_markets_without_resolution(db) if record else []
    ids = list(
        dict.fromkeys(
            [p["market_id"] for p in open_] + sorted(edge_markets) + forecast_ids
        )
    )
    summary = SettleSummary(checked=len(ids))
    for m in _fetch_closed(ids):
        yes = resolved_yes(m)
        if yes is None:
            continue
        if record:
            res = record_resolution(db, m, yes)
            if res is None:
                summary.resolutions_recorded += 1
            elif res == "unverified":
                summary.resolutions_unverified += 1
        for p in (x for x in open_ if x["market_id"] == m.id):
            pnl = settle_position(db, p["id"], (p["side"] == "yes") == yes)
            fees = float(p["fees"] or 0)
            summary.positions_settled += 1
            summary.realized_pnl += pnl - fees
            summary.fees += fees
            summary.fees_unknown += 1 if p["fees_unknown"] else 0
            audit(
                db,
                "SETTLED",
                m.id,
                {
                    "side": p["side"],
                    "shares": p["shares"],
                    "yesWon": yes,
                    "pnl": pnl,  # gross; fees below
                    "fees": fees,
                    "fees_unknown": bool(p["fees_unknown"]),
                    "paper": p["paper"] == 1,
                },
            )
        if m.id in edge_markets:
            mark_edges_resolved(db, m.id, yes)
            summary.edges_resolved += 1
    return summary
