"""Price a basket that buys one share of every outcome of an event, on real asks.

Two baskets need no CTF operation (no split, merge or convert): bought as a
taker and held to resolution, when exactly one outcome resolves YES,

- YES on every outcome pays exactly 1 per basket;
- NO on every outcome pays exactly n − 1 per basket.

Every leg must hold the same number of shares, or the payoff is not fixed. The
basket is walked level by level on every leg's asks at once: one more basket
costs the sum of each leg's marginal ask plus its taker fee
(`trading/fees.fee_per_share`), and baskets are added while that sum is below
the payoff. The final size is then priced exactly with `trading/execution.walk_buy`
and `trading/fees.fill_fee` (fees charged and rounded per match). The best ask
alone never decides.

A leg with an unknown fee schedule, or an event whose `negRiskFeeBips` is set
(its meaning is not audited), makes the basket's fee unknown: no size, and no
net figure. pmbot never falls back to the gross edge.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from ..polymarket.types import BookLevel, FeeParams
from ..trading.execution import walk_buy
from ..trading.fees import fee_per_share, fill_fee

BasketKind = Literal["yes_all", "no_all"]
_EPS = 1e-9


@dataclass
class LegBook:
    market_id: str
    label: str  # outcome label, for the report
    asks: list[BookLevel]  # the asks of the token the basket buys
    fee: FeeParams | None
    min_order_size: float | None = None


@dataclass
class LegFill:
    market_id: str
    label: str
    shares: float
    vwap: float | None
    gross_cost: float
    fee: float | None


@dataclass
class BasketQuote:
    kind: BasketKind
    legs: int
    payoff: float  # per basket, at resolution
    touch_cost: float | None  # Σ best asks; None when a leg has no ask
    touch_gross_edge: float | None  # payoff − Σ best asks, before fees
    touch_net_edge: float | None  # payoff − Σ (best ask + fee per share)
    size: float  # baskets (= shares per leg) at a positive marginal net edge
    gross_cost: float
    fee: float | None
    cost: float | None  # gross + fee
    profit: float | None  # payoff × size − cost, held to resolution
    edge_per_basket: float | None
    fee_source: Literal["estimated", "unknown"]
    depth_limited: bool  # a leg's book ran out before the edge did
    below_min_size: bool  # size below some leg's minimum order size
    # Worst P&L if every leg but one fills (the missing outcome wins, for YES;
    # the basket pays n − 2, for NO). Negative = a loss.
    leg_risk_pnl: float | None
    fills: list[LegFill] = field(default_factory=list)
    note: str | None = None


def _floor2(n: float) -> float:
    return math.floor(n * 100 + 1e-9) / 100


def _levels(asks: list[BookLevel], fee: FeeParams) -> list[tuple[float, float]]:
    """(net cost per share, size) per level, cheapest first; the net cost is made
    non-decreasing so the walk keeps the exchange's fill order."""
    out: list[tuple[float, float]] = []
    floor = 0.0
    for lv in sorted(
        (lv for lv in asks if 0 < lv.price < 1 and lv.size > _EPS),
        key=lambda lv: lv.price,
    ):
        floor = max(floor, lv.price + fee_per_share(fee, lv.price))
        out.append((floor, lv.size))
    return out


def basket_size(
    levels: list[list[tuple[float, float]]], payoff: float
) -> tuple[float, bool]:
    """Baskets bought while the summed marginal net cost is below the payoff.
    Returns (size, depth_limited)."""
    idx = [0] * len(levels)
    left = [lv[0][1] if lv else 0.0 for lv in levels]
    size = 0.0
    while True:
        if any(i >= len(lv) for i, lv in zip(idx, levels, strict=True)):
            return size, True
        marginal = sum(lv[i][0] for i, lv in zip(idx, levels, strict=True))
        if marginal >= payoff - _EPS:
            return size, False
        step = min(left)
        size += step
        for k, lv in enumerate(levels):
            left[k] -= step
            if left[k] <= _EPS:
                idx[k] += 1
                left[k] = lv[idx[k]][1] if idx[k] < len(lv) else 0.0


def price_basket(
    kind: BasketKind, legs: list[LegBook], *, fee_unknown_reason: str | None = None
) -> BasketQuote:
    """Price the YES-on-all or NO-on-all basket of one event's outcomes."""
    n = len(legs)
    payoff = 1.0 if kind == "yes_all" else float(n - 1)
    bests = [
        min(
            (lv.price for lv in leg.asks if 0 < lv.price < 1 and lv.size > 0),
            default=None,
        )
        for leg in legs
    ]
    touch = (
        None
        if any(b is None for b in bests)
        else sum(b for b in bests if b is not None)
    )
    unknown = fee_unknown_reason or (
        "a leg's fee schedule is unknown"
        if any(leg.fee is None for leg in legs)
        else None
    )
    touch_net = None
    if touch is not None and unknown is None:
        touch_net = payoff
        for b, leg in zip(bests, legs, strict=True):
            if b is not None and leg.fee is not None:
                touch_net -= b + fee_per_share(leg.fee, b)
    base = BasketQuote(
        kind=kind,
        legs=n,
        payoff=payoff,
        touch_cost=round(touch, 6) if touch is not None else None,
        touch_gross_edge=round(payoff - touch, 6) if touch is not None else None,
        touch_net_edge=round(touch_net, 6) if touch_net is not None else None,
        size=0.0,
        gross_cost=0.0,
        fee=None,
        cost=None,
        profit=None,
        edge_per_basket=None,
        fee_source="unknown" if unknown else "estimated",
        depth_limited=False,
        below_min_size=False,
        leg_risk_pnl=None,
    )
    if n < 2:
        base.note = "fewer than two outcomes"
        return base
    if touch is None:
        base.note = "an outcome has no ask"
        return base
    if unknown:
        base.note = f"fee unknown ({unknown}): not sized, never priced gross"
        return base

    fees = [leg.fee for leg in legs]
    assert all(f is not None for f in fees)
    size, depth_limited = basket_size(
        [_levels(leg.asks, leg.fee) for leg in legs if leg.fee is not None], payoff
    )
    size = _floor2(size)
    base.depth_limited = depth_limited
    if size <= 0:
        base.note = "no basket at a positive net edge"
        return base

    fills: list[LegFill] = []
    for leg in legs:
        est = walk_buy(leg.asks, size)
        q = fill_fee(leg.fee, [(s, p, "taker") for s, p in est.matches])
        fills.append(
            LegFill(
                leg.market_id,
                leg.label,
                est.fillable_shares,
                est.gross_vwap,
                est.gross_cost,
                q.fee,
            )
        )
    gross = sum(f.gross_cost for f in fills)
    fee = round(sum(f.fee or 0.0 for f in fills), 5)
    cost = gross + fee
    profit = payoff * size - cost
    leg_costs = [f.gross_cost + (f.fee or 0.0) for f in fills]
    worst_payoff = 0.0 if kind == "yes_all" else (n - 2) * size
    leg_risk = worst_payoff - (cost - min(leg_costs))
    base.size = size
    base.gross_cost = round(gross, 6)
    base.fee = fee
    base.cost = round(cost, 6)
    base.profit = round(profit, 6)
    base.edge_per_basket = round(profit / size, 6)
    base.below_min_size = any(
        leg.min_order_size is not None and size < leg.min_order_size for leg in legs
    )
    base.leg_risk_pnl = round(leg_risk, 6)
    base.fills = fills
    return base
