"""Depth-aware execution prices: one book walk shared by sizing and paper fills.

A best ask is the price of the first level only. Buying more than that level
holds walks up the book, so the price paid is a volume-weighted average (VWAP)
over the levels used, and the last level touched sets the marginal price, which
is the limit an order must carry to fill all of it.

Every figure here is gross of fees and assumes the book does not move.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..polymarket.types import BookLevel

_EPS = 1e-9


@dataclass(frozen=True)
class ExecutionEstimate:
    requested_shares: float
    fillable_shares: float
    unfilled_shares: float
    best_price: float | None  # best ask for a buy
    gross_vwap: float | None  # over the fillable shares only
    gross_cost: float
    marginal_price: float | None  # price of the last level used
    levels_used: int


def _valid(asks: list[BookLevel]) -> list[BookLevel]:
    """Tradeable ask levels, cheapest first (sorted here, whatever the source)."""
    return sorted((lv for lv in asks if 0 < lv.price < 1 and lv.size > _EPS), key=lambda lv: lv.price)


def walk_buy(
    asks: list[BookLevel],
    shares: float,
    *,
    max_price: float | None = None,
    max_cost: float | None = None,
) -> ExecutionEstimate:
    """Buy up to `shares` from the asks, best first, never above `max_price` and
    never spending more than `max_cost`."""
    left, cost, filled, used = max(shares, 0.0), 0.0, 0.0, 0
    marginal: float | None = None
    levels = _valid(asks)
    for lv in levels:
        if left <= _EPS:
            break
        if max_price is not None and lv.price > max_price + _EPS:
            break
        take = min(left, lv.size)
        if max_cost is not None:
            take = min(take, max((max_cost - cost) / lv.price, 0.0))
        if take <= _EPS:
            break
        cost += take * lv.price
        filled += take
        left -= take
        used += 1
        marginal = lv.price
    return ExecutionEstimate(
        requested_shares=shares,
        fillable_shares=round(filled, 6),
        unfilled_shares=round(max(shares - filled, 0.0), 6),
        best_price=levels[0].price if levels else None,
        gross_vwap=(cost / filled) if filled > _EPS else None,
        gross_cost=round(cost, 6),
        marginal_price=marginal,
        levels_used=used,
    )


def kelly_optimal_shares(win_prob: float, asks: list[BookLevel], bankroll: float) -> float:
    """Full-Kelly share count on a real book: maximize the expected log of wealth
    q·ln(B − C(n) + n) + (1 − q)·ln(B − C(n)), with C(n) the cost of buying n
    shares by walking the asks (cheapest first).

    C is convex (prices rise level by level), so the objective is concave with
    one maximum. Within a level at price p the first-order condition
    q(1 − p)·W_no = (1 − q)·p·W_yes is linear in the shares bought there, so each
    level is solved in closed form: no iteration, always terminates. On a book
    with one level this reduces to f* = (q − p)/(1 − p) of the bankroll."""
    return kelly_walk(win_prob, asks, bankroll)[0]


def kelly_walk(win_prob: float, asks: list[BookLevel], bankroll: float) -> tuple[float, bool]:
    """(full-Kelly shares, book_exhausted): exhausted means the optimum lies past
    the last level, so the book, not Kelly, set the count."""
    q, n, cost = win_prob, 0.0, 0.0
    if bankroll <= 0 or not 0 < q < 1:
        return 0.0, False
    for lv in _valid(asks):
        p = lv.price
        w_no, w_yes = bankroll - cost, bankroll - cost + n
        # Marginal gain of one more share at this price; stop once it is not positive.
        numer = q * (1 - p) * w_no - (1 - q) * p * w_yes
        if numer <= 0:
            return n, False
        x = numer / (p * (1 - p))
        if x <= lv.size:
            return n + x, False
        n += lv.size
        cost += lv.size * p
    return n, n > 0
