"""Calibration from realized settlements of positions we actually took, joined with
the model's and the market's view at entry. Probabilities are expressed for YES,
so a NO position's outcome is flipped back to the YES outcome."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from ..db.repo import Row, settled_positions
from .brier import Forecast, ReliabilityBucket, brier_score, reliability, skill_score


@dataclass
class CategoryCalibration:
    category: str
    n: int
    brier_model: float | None
    brier_market: float | None
    skill: float | None


@dataclass
class CalibrationResult:
    n: int
    brier_model: float | None
    brier_market: float | None
    skill: float | None
    realized_pnl: float  # net of the positions' known fees
    by_category: list[CategoryCalibration] = field(default_factory=list)
    reliability: list[ReliabilityBucket] = field(default_factory=list)
    fees: float = 0.0
    fees_unknown: int = 0  # positions with fills of unknown fee
    # Positions paid $0.50 a share: in the P&L above, in no score (nobody won).
    splits: int = 0


def _forecast(p: Row, prob: float) -> Forecast:
    yes_won = (
        p["settled_outcome"] == 1 if p["side"] == "yes" else p["settled_outcome"] == 0
    )
    return Forecast(prob, 1 if yes_won else 0)


def _scores(rows: list[Row]) -> tuple[float | None, float | None]:
    bm = brier_score([_forecast(p, p["model_prob_at_entry"]) for p in rows])
    bk = brier_score(
        [
            _forecast(p, p["market_prob_at_entry"])
            for p in rows
            if p["market_prob_at_entry"] is not None
        ]
    )
    return bm, bk


def compute_calibration(
    db: sqlite3.Connection, paper: bool | None = None
) -> CalibrationResult:
    settled = [
        p
        for p in settled_positions(db, paper)
        if p["model_prob_at_entry"] is not None and p["settled_outcome"] is not None
    ]
    rows = [p for p in settled if p["settled_outcome"] in (0, 1)]
    cats: dict[str, list[Row]] = {}
    for r in rows:
        cats.setdefault(r["category"] or "Uncategorized", []).append(r)
    by_category = []
    for category, rs in cats.items():
        bm, bk = _scores(rs)
        by_category.append(
            CategoryCalibration(category, len(rs), bm, bk, skill_score(bm, bk))
        )
    bm, bk = _scores(rows)
    return CalibrationResult(
        n=len(rows),
        brier_model=bm,
        brier_market=bk,
        skill=skill_score(bm, bk),
        realized_pnl=sum((p["realized_pnl"] or 0) - (p["fees"] or 0) for p in settled),
        fees=sum(p["fees"] or 0 for p in settled),
        fees_unknown=sum(1 for p in settled if p["fees_unknown"]),
        splits=len(settled) - len(rows),
        by_category=sorted(by_category, key=lambda c: -c.n),
        reliability=reliability([_forecast(p, p["model_prob_at_entry"]) for p in rows]),
    )
