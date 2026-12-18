from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from typing import Any, Literal

from ..db import now_sec
from ..db.repo import insert_edge
from ..polymarket.normalize import market_probability, round_to
from ..polymarket.types import PmMarket
from .types import Confidence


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
