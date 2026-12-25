"""What selling a position into the current order book would raise.

A snapshot estimate, not a fill: the book can move the moment after it is read,
and execute_order() reads it again when an order is actually placed. The net
figures subtract the taker fee of the sale, level by level; with an unknown fee
schedule they stay None rather than guessed."""

from __future__ import annotations

from dataclasses import dataclass

from ..polymarket.types import FeeParams, PmOrderBook
from .execution import walk_sell
from .fees import fill_fee


@dataclass
class LiquidationEstimate:
    requested_shares: float
    liquidatable_shares: float  # what the visible bids can absorb
    unliquidated_shares: float  # the rest: no bid for it right now
    gross_proceeds: float  # dollars for the liquidatable shares
    gross_vwap: float | None  # average price over the liquidatable shares only
    best_bid: float | None
    levels_used: int
    exit_fee: float | None = None  # None: the fee schedule is unknown
    net_proceeds: float | None = None
    net_vwap: float | None = None
    book_at: float | None = None  # when pmbot fetched the book (epoch seconds)
    last_change_at: float | None = None  # the exchange's own time: its last change


def estimate_liquidation(
    book: PmOrderBook,
    shares: float,
    book_at: float | None = None,
    *,
    fee: FeeParams | None = None,
) -> LiquidationEstimate:
    """Walk the bids best-first (the same walk paper sells use). The VWAP covers
    only shares that can actually be sold; it is never stretched over shares the
    book cannot take."""
    est = walk_sell(book.bids, shares)
    exit_fee = fill_fee(fee, [(s, p, "taker") for s, p in est.matches]).fee
    net = None if exit_fee is None else est.gross_cost - exit_fee
    return LiquidationEstimate(
        requested_shares=shares,
        liquidatable_shares=est.fillable_shares,
        unliquidated_shares=est.unfilled_shares,
        gross_proceeds=est.gross_cost,
        gross_vwap=est.gross_vwap,
        best_bid=book.best_bid,
        levels_used=est.levels_used,
        exit_fee=exit_fee,
        net_proceeds=net,
        net_vwap=(
            net / est.fillable_shares
            if net is not None and est.fillable_shares > 0
            else None
        ),
        book_at=book_at,
        last_change_at=book.timestamp,
    )
