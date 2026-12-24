"""Edge: the model's probability against the market's, gross and net of fees.

The scan edge (model − market at the Gamma quote) drives the signal, the
confidence label, the scan filter and alerts; its net value is reported next
to it. Sizing and the gates use net Kelly (`risk/kelly.py`): the executable
edge after the estimated taker fee, level by level. An unknown fee schedule
gives an unknown net edge (None), never the gross one, and no size.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

from ..db import now_sec
from ..db.repo import insert_edge
from ..polymarket.normalize import market_probability, round_to
from ..polymarket.types import PmMarket, Side
from ..trading.fees import fee_per_share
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


def alert_fee_class(edge: float, net_edge: float | None, threshold: float) -> str:
    """What an edge alert (raised on the gross edge) means after the estimated
    taker fee: 'net' — still at least `threshold` after fees; 'gross_only' —
    fees take it below; 'fee_unknown' — no fee schedule, no conclusion."""
    if net_edge is None:
        return "fee_unknown"
    return "net" if abs(net_edge) >= threshold - 1e-12 else "gross_only"


@dataclass
class NetEdge:
    """The executable edge of the sized buy, net of its estimated taker fee.

    basis: `sized_fill` — the fee of the recommended shares, level by level, as
    a paper fill would book it; `best_ask` / `gamma_ask` — no size, so the fee
    per share at the best price. This is the edge net Kelly sized on."""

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


def net_edge_at_fill(kelly: KellyResult | None) -> NetEdge | None:
    """The executable edge of what `analyze` recommends, gross and net of fees,
    as net Kelly sized it (`risk/kelly.py` prices the fee level by level)."""
    if kelly is None or kelly.entry_price is None:
        return None
    sized = kelly.shares > 0
    unknown = kelly.fee_source == "unknown"
    basis: Literal["sized_fill", "best_ask", "gamma_ask"] = (
        "sized_fill"
        if sized and kelly.pricing_source == "clob"
        else "best_ask" if kelly.pricing_source == "clob" else "gamma_ask"
    )
    return NetEdge(
        side=kelly.side,
        basis=basis,
        price=kelly.entry_price,
        shares=kelly.shares if sized else 0.0,
        gross_edge=(
            kelly.gross_edge if kelly.gross_edge is not None else kelly.executable_edge
        ),
        fee=kelly.fee if sized else None,
        fee_per_share=None if unknown else kelly.fee_per_share,
        net_edge=None if unknown else round(kelly.executable_edge, 4),
        fee_source="unknown" if unknown else "estimated",
    )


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
