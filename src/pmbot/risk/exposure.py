"""Total exposure: the capital already committed to open positions and orders of
ONE account, so a split order cannot walk past the cap one small slice at a time.

PAPER: the local paper ledger is the account, so it is the source of truth.

LIVE: the exchange is the source of truth, never the local ledger alone:
    1. cost basis of every wallet position (Data API) in a market that has not
       resolved — positions opened outside pmbot included;
    2. the unfilled remainder of every open BUY order (CLOB), at its limit;
    3. live BUY fills pmbot recorded within `risk.wallet_index_lag_seconds`:
       the Data API indexes new positions with a delay, so a just-filled order
       may be neither an open order nor a wallet position yet. Counting it can
       double-count for that window; that errs on the safe side;
    4. every local BUY whose submission outcome is unknown, at its full size and
       bound (worst case) until `pmbot sync` resolves it.
If any live source cannot be read, the caller must refuse the BUY."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..db import now_sec
from ..db.repo import get_open_positions
from ..utils.bot_config import num_setting


def unresolved_buy_worst_case(db: sqlite3.Connection, mode: str) -> float:
    from ..trading.ledger import unresolved_buy_worst_case as worst

    return worst(db, mode)


@dataclass
class Exposure:
    mode: str
    total: float
    parts: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "total": round(self.total, 2),
            **{k: round(v, 2) for k, v in self.parts.items()},
        }


def paper_exposure(db: sqlite3.Connection) -> Exposure:
    positions = sum(p["shares"] * p["avg_price"] for p in get_open_positions(db, True))
    return Exposure("paper", positions, {"positions": positions})


def _live_sources() -> tuple[list[Any], list[Any]]:
    """(wallet positions, open orders) of the configured wallet. Raises on failure."""
    from ..polymarket.public import list_wallet_positions
    from ..polymarket.trading import account_wallet, list_open_orders

    return list_wallet_positions(account_wallet()), list_open_orders()


# Replaced in tests; production reads the exchange.
live_sources: Callable[[], tuple[list[Any], list[Any]]] = _live_sources


def recent_live_buy_fills(db: sqlite3.Connection) -> float:
    since = now_sec() - int(num_setting("risk.wallet_index_lag_seconds"))
    v = db.execute(
        "SELECT COALESCE(SUM(notional), 0) FROM trades"
        " WHERE paper = 0 AND action = 'buy' AND status = 'matched' AND timestamp >= ?",
        (since,),
    ).fetchone()[0]
    return float(v or 0.0)


def recent_live_buy_shares(db: sqlite3.Connection, asset_id: str) -> float:
    """Live shares of one token bought within the wallet-index lag window: they
    may be held already while the Data API does not list them yet."""
    since = now_sec() - int(num_setting("risk.wallet_index_lag_seconds"))
    v = db.execute(
        "SELECT COALESCE(SUM(shares), 0) FROM trades WHERE paper = 0 AND action = 'buy'"
        " AND status = 'matched' AND asset_id = ? AND timestamp >= ?",
        (asset_id, since),
    ).fetchone()[0]
    return float(v or 0.0)


def live_exposure(db: sqlite3.Connection) -> Exposure:
    positions, orders = live_sources()
    # Redeemable = the market resolved: the tokens are worth $1 or $0 and can no
    # longer be traded, so they hold no capital at risk (a loser's cost is gone).
    held = sum(
        max(0.0, p.cost_basis) for p in positions if not getattr(p, "redeemable", False)
    )
    resting = sum(
        o.price * max(0.0, o.size - o.filled)
        for o in orders
        if str(o.side).upper() == "BUY"
    )
    recent = recent_live_buy_fills(db)
    unknown = unresolved_buy_worst_case(db, "live")
    return Exposure(
        "live",
        held + resting + recent + unknown,
        {
            "positions": held,
            "open_buy_orders": resting,
            "recent_fills": recent,
            "unknown_orders": unknown,
        },
    )


def live_held_shares(asset_id: str) -> tuple[float, float]:
    """(shares held in the wallet, shares already offered in open SELL orders) for one token."""
    positions, orders = live_sources()
    held = sum(
        p.size
        for p in positions
        if p.asset_id == asset_id and not getattr(p, "redeemable", False)
    )
    offered = sum(
        max(0.0, o.size - o.filled)
        for o in orders
        if o.asset_id == asset_id and str(o.side).upper() == "SELL"
    )
    return held, offered


def measure_exposure(db: sqlite3.Connection, paper: bool) -> Exposure:
    return paper_exposure(db) if paper else live_exposure(db)
