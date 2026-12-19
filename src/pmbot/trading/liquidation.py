"""What selling a position into the current order book would raise.

A snapshot estimate, not a fill: the book can move the moment after it is read,
and execute_order() reads it again when an order is actually placed. Gross only —
pmbot has no fee model yet, so net figures stay None rather than guessed."""

from __future__ import annotations

from dataclasses import dataclass

from ..polymarket.types import PmOrderBook
from .execution import walk_sell


@dataclass
class LiquidationEstimate:
    requested_shares: float
    liquidatable_shares: float  # what the visible bids can absorb
    unliquidated_shares: float  # the rest: no bid for it right now
    gross_proceeds: float  # dollars for the liquidatable shares
    gross_vwap: float | None  # average price over the liquidatable shares only
    best_bid: float | None
    levels_used: int
    net_proceeds: float | None = None  # needs a fee model
    net_vwap: float | None = None
    book_at: float | None = None  # book timestamp (epoch seconds), when known


def estimate_liquidation(
    book: PmOrderBook, shares: float, book_at: float | None = None
) -> LiquidationEstimate:
    """Walk the bids best-first (the same walk paper sells use). The VWAP covers
    only shares that can actually be sold; it is never stretched over shares the
    book cannot take."""
    est = walk_sell(book.bids, shares)
    return LiquidationEstimate(
        requested_shares=shares,
        liquidatable_shares=est.fillable_shares,
        unliquidated_shares=est.unfilled_shares,
        gross_proceeds=est.gross_cost,
        gross_vwap=est.gross_vwap,
        best_bid=book.best_bid,
        levels_used=est.levels_used,
        book_at=book_at if book_at is not None else book.timestamp,
    )
