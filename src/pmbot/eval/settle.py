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
from ..polymarket.normalize import normalize_market
from ..polymarket.public import public_client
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


def _fetch_many(ids: list[str]) -> list[PmMarket]:
    out: list[PmMarket] = []
    numeric = [int(i) for i in ids if i.isdigit()]
    for i in range(0, len(numeric), 50):
        chunk = numeric[i : i + 50]
        page = (
            public_client()
            .list_markets(ids=chunk, closed=True, page_size=len(chunk))
            .first_page()
        )
        out.extend(normalize_market(m) for m in page.items)
    return out


@dataclass
class SettleSummary:
    checked: int
    positions_settled: int = 0
    edges_resolved: int = 0
    realized_pnl: float = 0.0


def sync_settlements(db: sqlite3.Connection) -> SettleSummary:
    open_ = get_open_positions(db)
    edge_markets = {e["market_id"] for e in unresolved_edge_markets(db)}
    ids = list(dict.fromkeys([p["market_id"] for p in open_] + sorted(edge_markets)))
    summary = SettleSummary(checked=len(ids))
    for m in _fetch_many(ids):
        yes = resolved_yes(m)
        if yes is None:
            continue
        for p in (x for x in open_ if x["market_id"] == m.id):
            pnl = settle_position(db, p["id"], (p["side"] == "yes") == yes)
            summary.positions_settled += 1
            summary.realized_pnl += pnl
            audit(
                db,
                "SETTLED",
                m.id,
                {
                    "side": p["side"],
                    "shares": p["shares"],
                    "yesWon": yes,
                    "pnl": pnl,
                    "paper": p["paper"] == 1,
                },
            )
        if m.id in edge_markets:
            mark_edges_resolved(db, m.id, yes)
            summary.edges_resolved += 1
    return summary
