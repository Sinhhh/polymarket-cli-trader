"""Depth-aware execution prices: one book walk shared by sizing and paper fills.

A best ask is the price of the first level only. Buying more than that level
holds walks up the book, so the price paid is a volume-weighted average (VWAP)
over the levels used, and the last level touched sets the marginal price, which
is the limit an order must carry to fill all of it.

Every figure here is gross of fees (trading/fees.py prices the matches) and
assumes the book does not move.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..polymarket.types import BookLevel, FeeParams, PmOrderBook
from .fees import fill_fee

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
    # (shares, price) taken at each level, in order: one match each, which is
    # how fees are charged (trading/fees.py).
    matches: tuple[tuple[float, float], ...] = ()


def _valid(asks: list[BookLevel]) -> list[BookLevel]:
    """Tradeable ask levels, cheapest first (sorted here, whatever the source)."""
    return sorted(
        (lv for lv in asks if 0 < lv.price < 1 and lv.size > _EPS),
        key=lambda lv: lv.price,
    )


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
    matches: list[tuple[float, float]] = []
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
        matches.append((take, lv.price))
    return ExecutionEstimate(
        requested_shares=shares,
        fillable_shares=round(filled, 6),
        unfilled_shares=round(max(shares - filled, 0.0), 6),
        best_price=levels[0].price if levels else None,
        gross_vwap=(cost / filled) if filled > _EPS else None,
        gross_cost=round(cost, 6),
        marginal_price=marginal,
        levels_used=used,
        matches=tuple(matches),
    )


def max_shares_within_notional(
    asks: list[BookLevel], shares: float, cap: float
) -> float:
    """The largest count ≤ `shares` whose worst-case notional (count × the price of
    the level the last share comes from, i.e. the limit an order needs) stays
    within `cap`. This is how the mandate measures an order."""
    best, cum = 0.0, 0.0
    for lv in _valid(asks):
        if cum >= shares - _EPS:
            break
        top = min(cum + lv.size, shares)
        # Any count in (cum, top] needs a limit of lv.price.
        best = max(best, min(top, cap / lv.price)) if cap / lv.price > cum else best
        cum = top
    return best


def walk_sell(
    bids: list[BookLevel], shares: float, *, min_price: float | None = None
) -> ExecutionEstimate:
    """Sell up to `shares` into the bids, best (highest) first, never below
    `min_price`. `best_price` is the best bid; `gross_cost` is the proceeds."""
    levels = sorted(
        (lv for lv in bids if 0 < lv.price < 1 and lv.size > _EPS),
        key=lambda lv: -lv.price,
    )
    left, proceeds, sold, used = max(shares, 0.0), 0.0, 0.0, 0
    marginal: float | None = None
    matches: list[tuple[float, float]] = []
    for lv in levels:
        if left <= _EPS:
            break
        if min_price is not None and lv.price < min_price - _EPS:
            break
        take = min(left, lv.size)
        proceeds += take * lv.price
        sold += take
        left -= take
        used += 1
        marginal = lv.price
        matches.append((take, lv.price))
    return ExecutionEstimate(
        requested_shares=shares,
        fillable_shares=round(sold, 6),
        unfilled_shares=round(max(shares - sold, 0.0), 6),
        best_price=levels[0].price if levels else None,
        gross_vwap=(proceeds / sold) if sold > _EPS else None,
        gross_cost=round(proceeds, 6),
        marginal_price=marginal,
        levels_used=used,
        matches=tuple(matches),
    )


def simulate_paper_fill(
    book: PmOrderBook, action: str, shares: float, bound: float
) -> ExecutionEstimate:
    """A paper fill against the real book: a buy walks the asks up to `bound`, a
    sell walks the bids down to it (`bound` = the limit, or touch ± slippage).
    Whatever the book cannot fill within the bound is not filled: paper has no
    resting orders. Assumes pmbot is the only taker and the book does not move."""
    if action == "buy":
        return walk_buy(book.asks, shares, max_price=bound)
    return walk_sell(book.bids, shares, min_price=bound)


def pretrade_estimate(
    book: PmOrderBook,
    action: str,
    shares: float,
    bound: float,
    fee: FeeParams | None,
    *,
    observed_at: int,
) -> tuple[ExecutionEstimate, dict[str, Any]]:
    """What the book said right before an order: the immediate fill a paper order
    would get (`simulate_paper_fill`), its fee, and the touch and mid it starts
    from. Stored on the order (`orders.pretrade`) so fills can be measured
    against it; the walk itself is returned for the paper fill to reuse."""
    est = simulate_paper_fill(book, action, shares, bound)
    quote = fill_fee(fee, [(s, p, "taker") for s, p in est.matches])
    bid, ask = book.best_bid, book.best_ask
    record: dict[str, Any] = {
        "v": 1,
        "observed_at": observed_at,
        "book_ts": book.timestamp,
        "best_bid": bid,
        "best_ask": ask,
        "mid": (
            round((bid + ask) / 2, 6) if bid is not None and ask is not None else None
        ),
        "touch": ask if action == "buy" else bid,
        "bound": bound,
        "requested_shares": shares,
        "est_shares": round(est.fillable_shares, 6),
        "est_vwap": round(est.gross_vwap, 6) if est.gross_vwap is not None else None,
        "est_cost": round(est.gross_cost, 6),
        "est_levels": est.levels_used,
        "est_fee": quote.fee,
        "est_fee_source": quote.source,
    }
    return est, record


def kelly_optimal_shares(
    win_prob: float, asks: list[BookLevel], bankroll: float
) -> float:
    """Full-Kelly share count on a real book: maximize the expected log of wealth
    q·ln(B − C(n) + n) + (1 − q)·ln(B − C(n)), with C(n) the cost of buying n
    shares by walking the asks (cheapest first).

    C is convex (prices rise level by level), so the objective is concave with
    one maximum. Within a level at price p the first-order condition
    q(1 − p)·W_no = (1 − q)·p·W_yes is linear in the shares bought there, so each
    level is solved in closed form: no iteration, always terminates. On a book
    with one level this reduces to f* = (q − p)/(1 − p) of the bankroll."""
    return kelly_walk(win_prob, asks, bankroll)[0]


def kelly_walk(
    win_prob: float, asks: list[BookLevel], bankroll: float
) -> tuple[float, bool]:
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
