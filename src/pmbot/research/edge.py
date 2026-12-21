"""Edge: the model's probability against the market's, gross and net of fees.

The gross edge (model − market) drives the signal, the confidence label, the
scan filter and every gate. The net edge is what is left after the estimated
taker fee (`trading/fees.py`); it is reported next to the gross edge and
recorded, but it changes no decision yet (net Kelly is a separate change).
An unknown fee schedule gives an unknown net edge (None), never the gross one.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

from ..db import now_sec
from ..db.repo import insert_edge
from ..polymarket.normalize import market_probability, round_to
from ..polymarket.types import BookLevel, PmMarket, Side
from ..trading.execution import walk_buy
from ..trading.fees import fee_per_share, fill_fee
from .types import Confidence

if TYPE_CHECKING:
    from ..risk.kelly import KellyResult

NetSource = Literal["estimated", "unknown"]


@dataclass
class EdgeSnapshot:
    market_id: str
    model_prob: float
    market_prob: float
    edge: float  # model − market: positive → YES underpriced, negative → YES overpriced
    confidence: Confidence
    signal: Literal["underpriced", "overpriced", "fair_value"]
    # True when the estimate rests on weak evidence (grade D). Such an "edge" is
    # mostly the model's prior disagreeing with the crowd — treat with suspicion.
    low_evidence: bool
    timestamp: int
    # Taker fee per share at the market price, and the edge left after it on the
    # side the edge points to (never past zero: a fee cannot turn an underpriced
    # YES into an underpriced NO). None when the fee schedule is unknown.
    fee_per_share: float | None = None
    net_edge: float | None = None
    fee_source: NetSource = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_confidence(abs_edge: float) -> Confidence:
    if abs_edge >= 0.1:
        return "very_high"
    if abs_edge >= 0.05:
        return "high"
    if abs_edge >= 0.02:
        return "moderate"
    return "low"


def compute_edge(
    market: PmMarket, probability_yes: float, evidence_grade: str
) -> EdgeSnapshot | None:
    mp = market_probability(market)
    if mp is None:
        return None
    edge = round_to(probability_yes - mp, 4)
    fps = net = None
    if market.fee is not None:
        # The edge points to YES (bought near mp) or NO (near 1 − mp).
        fps = fee_per_share(market.fee, mp if edge >= 0 else 1 - mp)
        net = round_to(math.copysign(max(0.0, abs(edge) - fps), edge), 4)
    return EdgeSnapshot(
        market_id=market.id,
        model_prob=probability_yes,
        market_prob=mp,
        edge=edge,
        confidence=classify_confidence(abs(edge)),
        signal=(
            "underpriced"
            if edge >= 0.02
            else "overpriced" if edge <= -0.02 else "fair_value"
        ),
        low_evidence=evidence_grade == "D",
        timestamp=now_sec(),
        fee_per_share=round(fps, 6) if fps is not None else None,
        net_edge=net,
        fee_source="estimated" if market.fee is not None else "unknown",
    )


@dataclass
class NetEdge:
    """The executable edge of the sized buy, net of its estimated taker fee.

    basis: `sized_fill` — the fee of the recommended shares, level by level, as
    a paper fill would book it; `best_ask` / `gamma_ask` — no size, so the fee
    per share at the price the gross edge was measured at."""

    side: Side
    basis: Literal["sized_fill", "best_ask", "gamma_ask"]
    price: float
    shares: float
    gross_edge: float
    fee: float | None  # dollars, for `sized_fill` only
    fee_per_share: float | None
    net_edge: float | None
    fee_source: NetSource

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def net_edge_at_fill(
    market: PmMarket, kelly: KellyResult | None, asks: list[BookLevel] | None
) -> NetEdge | None:
    """Net edge of what `analyze` recommends: on the CLOB, the fee of the sized
    fill walked over the same levels; otherwise at the price sizing used."""
    if kelly is None or kelly.entry_price is None:
        return None
    sized = kelly.pricing_source == "clob" and kelly.shares > 0 and bool(asks)
    basis: Literal["sized_fill", "best_ask", "gamma_ask"] = (
        "sized_fill"
        if sized
        else "best_ask" if kelly.pricing_source == "clob" else "gamma_ask"
    )
    out = NetEdge(
        side=kelly.side,
        basis=basis,
        price=kelly.entry_price,
        shares=kelly.shares if sized else 0.0,
        gross_edge=kelly.executable_edge,
        fee=None,
        fee_per_share=None,
        net_edge=None,
        fee_source="unknown",
    )
    if market.fee is None:
        return out
    if sized:
        est = walk_buy(asks or [], kelly.shares, max_price=kelly.limit_price)
        quote = fill_fee(market.fee, [(s, p, "taker") for s, p in est.matches])
        assert quote.fee is not None
        fps = quote.fee / kelly.shares
        out.fee = quote.fee
    else:
        fps = fee_per_share(market.fee, kelly.entry_price)
    out.fee_per_share = round(fps, 6)
    out.net_edge = round(kelly.executable_edge - fps, 4)
    out.fee_source = "estimated"
    return out


def record_edge(
    db: sqlite3.Connection, market: PmMarket, snap: EdgeSnapshot, report_id: int | None
) -> None:
    insert_edge(
        db,
        {
            "market_id": market.id,
            "slug": market.slug,
            "question": market.question,
            "category": market.category,
            "end_date": market.end_date,
            "timestamp": snap.timestamp,
            "model_prob": snap.model_prob,
            "market_prob": snap.market_prob,
            "edge": snap.edge,
            "confidence": snap.confidence,
            "report_id": report_id,
        },
    )


_IMPACT_WEIGHT = {"high": 3, "moderate": 2, "low": 1}


def driver_lean(drivers: list[Any]) -> float:
    """Impact-weighted lean of the report's own drivers: +1 all toward YES, −1 all toward NO."""
    total = sum(_IMPACT_WEIGHT.get(dr.impact, 1) for dr in drivers)
    if not total:
        return 0.0
    return (
        sum(
            _IMPACT_WEIGHT.get(dr.impact, 1) * (1 if dr.direction == "yes" else -1)
            for dr in drivers
        )
        / total
    )


def driver_conflict(probability_yes: float, drivers: list[Any]) -> str | None:
    """Warn when the probability points the opposite way from the report's own drivers."""
    lean = driver_lean(drivers)
    if (lean >= 0.5 and probability_yes < 0.3) or (
        lean <= -0.5 and probability_yes > 0.7
    ):
        side = "YES" if lean > 0 else "NO"
        return f"The report's drivers lean {side} but its probability is {probability_yes * 100:.0f}% YES — the estimate may be inverted."
    return None
