"""Kelly sizing for a binary contract that pays $1.

Buying a side at price c with true win probability q:
    f* = (q − c) / (1 − c)
which is the Kalshi bot's formula (YES: edge/(1−p), NO: |edge|/p) rewritten per
side. We price at the executable ask, not the midpoint, so the edge we size on
is one we can actually get.

On Polymarket a NO buy fills against the NO book, whose best ask mirrors the YES
best bid (NO ask ≈ 1 − YES bid) because the matching engine crosses
complementary orders.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Literal

from ..polymarket.types import PmMarket, Side
from ..utils.bot_config import num_setting


@dataclass
class KellyResult:
    side: Side
    entry_price: float | None
    executable_edge: float  # q − c for the chosen side
    fraction: float  # raw Kelly
    adjusted_fraction: float  # after multiplier + haircut
    shares: float
    dollars: float
    bankroll: float
    liquidity_adjusted: bool
    skipped_reason: str | None = None


def _floor2(n: float) -> float:
    return math.floor(n * 100 + 1e-9) / 100


def kelly_core(
    *,
    model_prob: float,
    yes_ask: float | None,
    no_ask: float | None,
    bankroll: float,
    multiplier: float,
    max_position_pct: float,
    min_edge: float,
    liquidity_haircut: float = 1.0,
    min_order_size: float | None = None,
) -> KellyResult:
    q = model_prob
    yes_edge = q - yes_ask if yes_ask is not None else -math.inf
    no_edge = 1 - q - no_ask if no_ask is not None else -math.inf
    side: Side = "yes" if yes_edge >= no_edge else "no"
    price = yes_ask if side == "yes" else no_ask
    win_prob = q if side == "yes" else 1 - q
    edge = yes_edge if side == "yes" else no_edge

    base = KellyResult(
        side=side,
        entry_price=price,
        executable_edge=edge if math.isfinite(edge) else 0.0,
        fraction=0.0,
        adjusted_fraction=0.0,
        shares=0.0,
        dollars=0.0,
        bankroll=bankroll,
        liquidity_adjusted=liquidity_haircut < 1,
    )

    if price is None:
        return replace(base, skipped_reason="No executable ask on either side")
    if price <= 0 or price >= 1:
        return replace(base, skipped_reason="Extreme price — cannot size")
    if edge < min_edge:
        return replace(
            base,
            skipped_reason=f"Executable edge {edge * 100:.1f}pp below {min_edge * 100:.0f}pp threshold",
        )
    if bankroll <= 0:
        return replace(base, skipped_reason="No available bankroll")

    fraction = (win_prob - price) / (1 - price)
    adjusted = fraction * multiplier * liquidity_haircut
    dollars_target = min(adjusted * bankroll, max_position_pct * bankroll)
    shares = _floor2(dollars_target / price)
    min_size = min_order_size or 0

    if shares <= 0 or shares < min_size:
        reason = (
            f"Size {shares:g} shares below market minimum {min_size:g}"
            if shares > 0
            else "Position too small for bankroll size"
        )
        return replace(
            base, fraction=fraction, adjusted_fraction=adjusted, skipped_reason=reason
        )
    return replace(
        base,
        fraction=fraction,
        adjusted_fraction=adjusted,
        shares=shares,
        dollars=round(shares * price, 2),
    )


def implied_no_ask(best_bid: float | None) -> float | None:
    """NO-side ask implied by the YES book."""
    return round(1 - best_bid, 4) if best_bid is not None and best_bid > 0 else None


def get_spread(m: PmMarket) -> float:
    if m.best_bid is not None and m.best_ask is not None:
        return round(m.best_ask - m.best_bid, 4)
    return (
        m.spread if m.spread is not None else 1.0
    )  # unknown spread → treat as very wide


def liquidity_grade(m: PmMarket) -> Literal["Excellent", "Good", "Poor"]:
    spread = get_spread(m)
    if spread <= 0.02 and m.volume_24h >= 50_000:
        return "Excellent"
    if spread <= 0.04 and m.volume_24h >= 5_000:
        return "Good"
    return "Poor"


def kelly_for_market(
    m: PmMarket, model_prob: float, bankroll: float, **overrides: Any
) -> KellyResult:
    """Size a position on a live market using bot settings."""
    thin = get_spread(m) > num_setting(
        "risk.liquidity_spread_threshold"
    ) or m.volume_24h < num_setting("risk.liquidity_volume_threshold")
    params: dict[str, Any] = {
        "model_prob": model_prob,
        "yes_ask": m.best_ask,
        "no_ask": implied_no_ask(m.best_bid),
        "bankroll": bankroll,
        "multiplier": num_setting("risk.kelly_multiplier"),
        "max_position_pct": num_setting("risk.max_position_pct"),
        "min_edge": num_setting("risk.min_edge_threshold"),
        "liquidity_haircut": num_setting("risk.liquidity_haircut") if thin else 1.0,
        "min_order_size": m.min_order_size,
        **overrides,
    }
    return kelly_core(**params)
