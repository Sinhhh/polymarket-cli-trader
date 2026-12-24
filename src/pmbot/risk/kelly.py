"""Kelly sizing for a binary contract that pays $1.

Buying a side at price c with true win probability q:
    f* = (q − c) / (1 − c)
which is the Kalshi bot's formula (YES: edge/(1−p), NO: |edge|/p) rewritten per
side. We price at the executable ask, not the midpoint, so the edge we size on
is one we can actually get.

On Polymarket a NO buy fills against the NO book, whose best ask mirrors the YES
best bid (NO ask ≈ 1 − YES bid) because the matching engine crosses
complementary orders.

`kelly_on_books` is the sizing `analyze` uses: it prices on the CLOB books of
both outcome tokens, walks the asks for the full-Kelly share count
(`trading.execution.kelly_optimal_shares`), applies the multiplier to that count,
and reports the VWAP and the marginal (limit) price. On a book with a single
deep level it gives exactly what `kelly_core` gives at that price. The
fractional rule (multiplier × full-Kelly shares) is a convention: with depth,
fractional Kelly has no single canonical definition.

Net of fees (net Kelly). A share bought at ask p as a taker costs
    c(p) = p + rate × (p(1 − p))^exponent        (trading/fees.py)
and still pays $1. Every step above uses c instead of p, level by level: the
side is chosen on the net edge at the best ask, a level is bought only while
win − c(p) ≥ min_edge, the log-optimal walk and the position cap (max cost)
include the fee, and `executable_edge` is win − (notional + fee) / shares. This
is exact for a binary contract with a per-share fee; it is not a haircut on the
gross size. c is made non-decreasing across levels (it is for any realistic
schedule), so the walk takes levels in the order the exchange fills them.

A market whose fee schedule is unknown is not sized: pmbot never falls back to
the gross edge. Callers that knowingly size gross (the backtests, which replay
records without fee data) pass `fee=NO_FEES` explicitly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from ..polymarket.types import BookLevel, FeeParams, PmMarket, PmOrderBook, Side
from ..research.role_policy import sizing_effects
from ..research.types import ResearchOutput, method_status, range_width
from ..trading.execution import kelly_walk, max_shares_within_notional, walk_buy
from ..trading.fees import fee_per_share, fill_fee
from ..utils.bot_config import num_setting

UNKNOWN_FEE_REASON = (
    "Fee schedule unknown for this market: no net Kelly size "
    "(pmbot never sizes on the gross edge)"
)


@dataclass
class KellyResult:
    side: Side
    entry_price: float | None
    executable_edge: float  # NET: win − (notional + fee) / shares for the chosen side
    fraction: float  # raw Kelly
    adjusted_fraction: float  # after multiplier + haircut
    shares: float
    dollars: float  # cash out: notional + estimated fee
    bankroll: float
    liquidity_adjusted: bool
    skipped_reason: str | None = None
    # The Kelly multiplier actually applied, and why it was lowered (empty when the
    # default applied). Filled in even when sizing is skipped.
    multiplier: float = 0.0
    multiplier_reasons: list[str] = field(default_factory=list)
    # Edge for the chosen side at the unfavourable end of the report's plausible
    # range (YES: low, NO: 1 − high). A warning input only — the range is not
    # calibrated, so it never replaces the point estimate in sizing.
    conservative_edge: float | None = None
    # Where the price came from. "clob": walked the order book of the side bought
    # (entry_price is then the VWAP); "gamma": the Gamma quote, informational only.
    pricing_source: Literal["clob", "gamma"] = "gamma"
    best_ask: float | None = None  # first ask level of the side bought
    limit_price: float | None = None  # marginal price: the limit that fills every share
    full_kelly_shares: float | None = None  # log-optimal shares before the multiplier
    levels_used: int = 0
    depth_limited: bool = False  # the book holds fewer shares than the target
    gamma_ask: float | None = None  # the Gamma quote for the same side, for comparison
    mandate_capped: bool = False  # cut to the mandate's per-order share/notional caps
    # Net Kelly: the edge before fees (win − VWAP, or − best ask when unsized),
    # the estimated taker fee of the sized shares, and the fee per share at the
    # price the edge was measured at. fee_source 'unknown' means not sized.
    gross_edge: float | None = None
    fee: float | None = None
    fee_per_share: float | None = None
    fee_source: Literal["estimated", "unknown"] = "estimated"


def _floor2(n: float) -> float:
    return math.floor(n * 100 + 1e-9) / 100


def _net_price(fee: FeeParams, p: float) -> float:
    """Cost of one share bought at ask p as a taker: price plus fee."""
    return p + fee_per_share(fee, p)


def _net_levels(
    asks: list[BookLevel], fee: FeeParams
) -> list[tuple[BookLevel, BookLevel]]:
    """(raw level, net level) pairs, cheapest raw price first. The net price is
    made non-decreasing so the net walk keeps the exchange's fill order."""
    out: list[tuple[BookLevel, BookLevel]] = []
    floor = 0.0
    for lv in sorted(
        (lv for lv in asks if 0 < lv.price < 1 and lv.size > 0), key=lambda lv: lv.price
    ):
        floor = max(floor, _net_price(fee, lv.price))
        out.append((lv, BookLevel(floor, lv.size)))
    return out


def kelly_core(
    *,
    model_prob: float,
    yes_ask: float | None,
    no_ask: float | None,
    bankroll: float,
    multiplier: float,
    max_position_pct: float,
    min_edge: float,
    fee: FeeParams | None,
    liquidity_haircut: float = 1.0,
    min_order_size: float | None = None,
    multiplier_reasons: list[str] | None = None,
    prob_range: tuple[float, float] | None = None,
) -> KellyResult:
    """Kelly at one price (the Gamma quote): informational only. Net of the taker
    fee at that price; no size when the fee schedule is unknown."""
    q = model_prob
    fees = fee or FeeParams(rate=0.0)

    def net(p: float | None) -> float | None:
        return _net_price(fees, p) if p is not None and 0 < p < 1 else p

    yes_c, no_c = net(yes_ask), net(no_ask)
    yes_edge = q - yes_c if yes_c is not None else -math.inf
    no_edge = 1 - q - no_c if no_c is not None else -math.inf
    side: Side = "yes" if yes_edge >= no_edge else "no"
    price = yes_ask if side == "yes" else no_ask
    cost = yes_c if side == "yes" else no_c
    win_prob = q if side == "yes" else 1 - q
    edge = yes_edge if side == "yes" else no_edge
    cons_edge = None
    if prob_range is not None and cost is not None:
        low, high = prob_range
        cons_edge = (low if side == "yes" else 1 - high) - cost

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
        multiplier=multiplier,
        multiplier_reasons=list(multiplier_reasons or []),
        conservative_edge=cons_edge,
        gross_edge=win_prob - price if price is not None else None,
        fee_per_share=(
            round(cost - price, 6) if cost is not None and price is not None else None
        ),
    )

    if fee is None:
        return replace(
            base,
            executable_edge=base.gross_edge or 0.0,
            conservative_edge=None,
            fee_per_share=None,
            fee_source="unknown",
            skipped_reason=UNKNOWN_FEE_REASON,
        )
    if price is None or cost is None:
        return replace(base, skipped_reason="No executable ask on either side")
    if price <= 0 or price >= 1 or cost >= 1:
        return replace(base, skipped_reason="Extreme price — cannot size")
    if edge < min_edge:
        return replace(
            base,
            skipped_reason=f"Executable edge {edge * 100:.1f}pp net of fees below {min_edge * 100:.0f}pp threshold",
        )
    if bankroll <= 0:
        return replace(base, skipped_reason="No available bankroll")

    fraction = (win_prob - cost) / (1 - cost)
    adjusted = fraction * multiplier * liquidity_haircut
    dollars_target = min(adjusted * bankroll, max_position_pct * bankroll)
    shares = _floor2(dollars_target / cost)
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
    quote = fill_fee(fees, [(shares, price, "taker")])
    fee_total = quote.fee or 0.0
    return replace(
        base,
        fraction=fraction,
        adjusted_fraction=adjusted,
        shares=shares,
        dollars=round(shares * price + fee_total, 2),
        fee=fee_total,
        executable_edge=win_prob - (shares * price + fee_total) / shares,
    )


def _best(asks: list[BookLevel] | None) -> float | None:
    prices = [lv.price for lv in asks or [] if 0 < lv.price < 1 and lv.size > 0]
    return min(prices) if prices else None


def kelly_on_books(
    *,
    model_prob: float,
    yes_asks: list[BookLevel] | None,
    no_asks: list[BookLevel] | None,
    bankroll: float,
    multiplier: float,
    max_position_pct: float,
    min_edge: float,
    fee: FeeParams | None,
    liquidity_haircut: float = 1.0,
    min_order_size: float | None = None,
    multiplier_reasons: list[str] | None = None,
    prob_range: tuple[float, float] | None = None,
    gamma_asks: tuple[float | None, float | None] = (None, None),
    max_order_shares: float | None = None,
    max_order_notional: float | None = None,
) -> KellyResult:
    """Depth-aware net Kelly. The side is chosen on the net edge at the best asks;
    edge, Kelly and the conservative edge all use the same execution cost (VWAP
    plus the estimated taker fee of the shares sized). No share is bought at a
    level whose own net edge is below `min_edge`. `fee=None` (unknown schedule)
    sizes nothing."""
    q = model_prob
    fees = fee or FeeParams(rate=0.0)
    yes_best, no_best = _best(yes_asks), _best(no_asks)
    yes_c = _net_price(fees, yes_best) if yes_best is not None else None
    no_c = _net_price(fees, no_best) if no_best is not None else None
    yes_edge = q - yes_c if yes_c is not None else -math.inf
    no_edge = 1 - q - no_c if no_c is not None else -math.inf
    side: Side = "yes" if yes_edge >= no_edge else "no"
    asks = (yes_asks if side == "yes" else no_asks) or []
    best = yes_best if side == "yes" else no_best
    best_c = yes_c if side == "yes" else no_c
    win = q if side == "yes" else 1 - q
    top_edge = yes_edge if side == "yes" else no_edge

    def cons(cost: float | None) -> float | None:
        if prob_range is None or cost is None:
            return None
        low, high = prob_range
        return (low if side == "yes" else 1 - high) - cost

    base = KellyResult(
        side=side,
        entry_price=best,
        executable_edge=top_edge if math.isfinite(top_edge) else 0.0,
        fraction=0.0,
        adjusted_fraction=0.0,
        shares=0.0,
        dollars=0.0,
        bankroll=bankroll,
        liquidity_adjusted=liquidity_haircut < 1,
        multiplier=multiplier,
        multiplier_reasons=list(multiplier_reasons or []),
        conservative_edge=cons(best_c),
        pricing_source="clob",
        best_ask=best,
        gamma_ask=gamma_asks[0] if side == "yes" else gamma_asks[1],
        gross_edge=win - best if best is not None else None,
        fee_per_share=(
            round(best_c - best, 6) if best_c is not None and best is not None else None
        ),
    )
    if fee is None:
        return replace(
            base,
            executable_edge=base.gross_edge or 0.0,
            conservative_edge=None,
            fee_per_share=None,
            fee_source="unknown",
            skipped_reason=UNKNOWN_FEE_REASON,
        )
    if best is None:
        return replace(base, skipped_reason="No asks on either CLOB book")
    if top_edge < min_edge:
        return replace(
            base,
            skipped_reason=f"Executable edge {top_edge * 100:.1f}pp net of fees at the best ask, below {min_edge * 100:.0f}pp threshold",
        )
    if bankroll <= 0:
        return replace(base, skipped_reason="No available bankroll")

    worst = win - min_edge  # the dearest net cost per share still worth paying
    pairs = _net_levels(asks, fees)
    eligible = [(raw, net) for raw, net in pairs if net.price <= worst + 1e-9]
    raw_eligible = [raw for raw, _ in eligible]
    net_eligible = [net for _, net in eligible]
    raw_worst = max(lv.price for lv in raw_eligible)
    n_full, exhausted = kelly_walk(win, net_eligible, bankroll)
    net_asks = [net for _, net in pairs]
    fraction = walk_buy(net_asks, n_full).gross_cost / bankroll
    adjusted = fraction * multiplier * liquidity_haircut
    target = n_full * multiplier * liquidity_haircut
    depth_limited = exhausted
    # The position cap counts the fee: notional + fee ≤ max_position_pct × bankroll.
    capped = walk_buy(net_eligible, target, max_cost=max_position_pct * bankroll)
    shares = capped.fillable_shares
    # The order must also pass the mandate, which measures shares × limit (the
    # marginal price), not the VWAP cost: size within it so the offer can execute.
    mandate_capped = False
    if max_order_shares is not None and shares > max_order_shares:
        shares, mandate_capped = max_order_shares, True
    if max_order_notional is not None:
        within = max_shares_within_notional(raw_eligible, shares, max_order_notional)
        if within + 1e-9 < shares:
            shares, mandate_capped = within, True
    shares = _floor2(shares)
    est = walk_buy(asks, shares, max_price=raw_worst)
    sized = replace(
        base,
        fraction=fraction,
        adjusted_fraction=adjusted,
        full_kelly_shares=round(n_full, 6),
        depth_limited=depth_limited,
        mandate_capped=mandate_capped,
    )
    min_size = min_order_size or 0
    if shares <= 0 or shares < min_size:
        reason = (
            f"Size {shares:g} shares below market minimum {min_size:g}"
            if shares > 0
            else "Position too small for bankroll size"
        )
        return replace(sized, skipped_reason=reason)
    vwap = est.gross_vwap
    assert vwap is not None
    fee_total = fill_fee(fees, [(s, p, "taker") for s, p in est.matches]).fee or 0.0
    net_cost = (est.gross_cost + fee_total) / shares
    return replace(
        sized,
        entry_price=vwap,
        executable_edge=win - net_cost,
        gross_edge=win - vwap,
        conservative_edge=cons(net_cost),
        limit_price=est.marginal_price,
        levels_used=est.levels_used,
        shares=shares,
        dollars=round(est.gross_cost + fee_total, 2),
        fee=fee_total,
        fee_per_share=round(fee_total / shares, 6),
    )


def kelly_multiplier_for(
    report: ResearchOutput, market_odds_mentions: list[str]
) -> tuple[float, list[str]]:
    """Half-Kelly by default; the lower "uncertain" multiplier when the estimate
    is shaky. Missing structure (no range, missing methods) counts as uncertain:
    the absence of evidence of agreement is not agreement."""
    base = num_setting("risk.kelly_multiplier")
    reasons: list[str] = []
    if report.confidence == "low":
        reasons.append("low confidence")
    if report.evidence_grade in ("C", "D"):
        reasons.append(f"evidence {report.evidence_grade}")
    if market_odds_mentions:
        reasons.append("possible market-price anchoring")
    policy = sizing_effects(report)  # role policy: can only tighten
    width = range_width(report)
    if width is not None:
        width += policy.extra_width
    if width is None:
        reasons.append("probability range unavailable")
    elif width > num_setting("research.max_range_width") + 1e-9:
        reasons.append(f"range {width * 100:.0f}pp wide")
    ms = method_status(report)
    if not ms.complete:
        reasons.append("insufficient method estimates")
    elif (
        ms.spread is not None
        and ms.spread > num_setting("research.max_method_spread") + 1e-9
    ):
        reasons.append("methods disagree")
    reasons += [f"role policy: {r}" for r in policy.uncertain_reasons or []]
    if not reasons:
        return base, []
    return min(base, num_setting("risk.kelly_multiplier_uncertain")), reasons


def multiplier_label(m: float) -> str:
    names = {1.0: "full Kelly", 0.5: "half-Kelly", 0.25: "quarter-Kelly"}
    return names.get(round(m, 4), f"{m:g}× Kelly")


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
    m: PmMarket,
    model_prob: float,
    bankroll: float,
    *,
    books: dict[str, PmOrderBook] | None = None,
    **overrides: Any,
) -> KellyResult:
    """Size a position on a live market using bot settings. With `books` (the YES
    and NO CLOB books) it sizes on the order books; without, on the Gamma quote,
    which callers must treat as informational."""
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
        # Net Kelly: the market's fee schedule; None (unknown) sizes nothing.
        "fee": m.fee,
        **overrides,
    }
    if books is not None:
        params.pop("yes_ask")
        params.pop("no_ask")
        return kelly_on_books(
            **params,
            yes_asks=books["yes"].asks if books.get("yes") else None,
            no_asks=books["no"].asks if books.get("no") else None,
            gamma_asks=(m.best_ask, implied_no_ask(m.best_bid)),
            max_order_shares=num_setting("mandate.max_shares_per_order"),
            max_order_notional=num_setting("mandate.max_notional_per_order"),
        )
    return kelly_core(**params)
