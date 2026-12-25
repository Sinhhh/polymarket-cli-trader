"""Point-in-time recall over pmbot's own forecast history.

Every recall takes a required `as_of` (epoch seconds). A past forecast is a
memory at `as_of` only if BOTH

- it was made by then (`research_reports.created_at <= as_of`), and
- pmbot had observed its outcome by then (the RESOLUTION event's
  `observed_at`, or a legacy edge label's `resolved_at`, `<= as_of`).

These are two timestamps, not one: a market that closed before `as_of` but
that pmbot only settled later is not a memory yet. A replay of a past decision
passes that decision's time. Nothing observed after `as_of` can reach a
result, including through the aggregates (tests/test_memory.py).

Only forecasts that were valid when made count (status 'resolved' in
`eval/forecast.classify`: made before the close and before the event started),
and one per market (the last made before the close), so a market researched
many times does not dominate. Examples are ranked by recency: weight
0.5 ** (age / half-life), age measured from `as_of`.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from ..eval.brier import Forecast, brier_score, skill_score
from ..eval.forecast import ForecastRecord, load_forecasts

DEFAULT_HALF_LIFE_DAYS = 90.0
MIN_SAMPLE = 30  # below this, aggregates are reported as anecdotes


@dataclass
class MemoryExample:
    report_id: int
    market_id: str
    slug: str | None
    category: str | None
    created_at: int
    outcome_observed_at: int
    p: float
    market_prob_at: float | None
    outcome: int
    error: float  # p − outcome: + = too high on YES
    weight: float  # recency weight at as_of


@dataclass
class MemoryStats:
    n: int
    brier: float | None
    market_brier: float | None  # on the forecasts with a market price at the time
    n_market: int
    skill: float | None  # 1 − brier / market brier, paired
    bias: float | None  # mean(p − outcome)
    weighted_bias: float | None  # the same, recency-weighted
    mean_forecast: float | None
    observed_rate: float | None


@dataclass
class Recall:
    as_of: int
    category: str | None
    excluded_market: str | None
    half_life_days: float
    stats: MemoryStats
    examples: list[MemoryExample] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def eligible(r: ForecastRecord, as_of: int) -> bool:
    """A memory at `as_of`: made by then, and its outcome observed by then."""
    return (
        r.created_at <= as_of
        and r.outcome is not None
        and r.resolution_observed_at is not None
        and r.resolution_observed_at <= as_of
        and r.status == "resolved"
    )


def _one_per_market(recs: list[ForecastRecord]) -> list[ForecastRecord]:
    last: dict[str, ForecastRecord] = {}
    for r in sorted(recs, key=lambda x: (x.created_at, x.report_id)):
        last[r.market_id] = r
    return list(last.values())


def _stats(ex: list[MemoryExample]) -> MemoryStats:
    if not ex:
        return MemoryStats(0, None, None, 0, None, None, None, None, None)
    model = [Forecast(e.p, e.outcome) for e in ex]
    paired = [e for e in ex if e.market_prob_at is not None]
    b_model_paired = brier_score([Forecast(e.p, e.outcome) for e in paired])
    b_market = brier_score(
        [
            Forecast(e.market_prob_at, e.outcome)
            for e in paired
            if e.market_prob_at is not None
        ]
    )
    w = sum(e.weight for e in ex)
    n = len(ex)
    return MemoryStats(
        n=n,
        brier=brier_score(model),
        market_brier=b_market,
        n_market=len(paired),
        skill=skill_score(b_model_paired, b_market),
        bias=sum(e.error for e in ex) / n,
        weighted_bias=(sum(e.error * e.weight for e in ex) / w) if w > 0 else None,
        mean_forecast=sum(e.p for e in ex) / n,
        observed_rate=sum(e.outcome for e in ex) / n,
    )


def recall(
    db: sqlite3.Connection,
    *,
    as_of: int,
    category: str | None = None,
    exclude_market: str | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    limit: int = 10,
) -> Recall:
    """Resolved past forecasts known at `as_of`, optionally in one category
    (case-insensitive), excluding one market (the one being researched)."""
    if not isinstance(as_of, int) or isinstance(as_of, bool):
        raise TypeError("recall() needs an integer as_of (epoch seconds)")
    if half_life_days <= 0:
        raise ValueError("half_life_days must be positive")
    cat = category.casefold() if category else None

    def matches(r: ForecastRecord) -> bool:
        if exclude_market is not None and r.market_id == exclude_market:
            return False
        return cat is None or (r.category or "").casefold() == cat

    # Filter on as_of BEFORE choosing one forecast per market: the choice itself
    # must not see forecasts made after as_of.
    pool = [r for r in load_forecasts(db) if matches(r)]
    # Nothing about forecasts that are not memories at as_of is reported, not even
    # how many there are: their count is itself information from after as_of.
    known = [r for r in pool if eligible(r, as_of)]
    chosen = _one_per_market(known)
    half_life = half_life_days * 86400
    ex = [
        MemoryExample(
            report_id=r.report_id,
            market_id=r.market_id,
            slug=r.slug,
            category=r.category,
            created_at=r.created_at,
            outcome_observed_at=r.resolution_observed_at or 0,
            p=r.p,
            market_prob_at=r.market_baseline,
            outcome=r.outcome or 0,
            error=r.p - (r.outcome or 0),
            weight=0.5 ** (max(as_of - r.created_at, 0) / half_life),
        )
        for r in chosen
    ]
    out = Recall(
        as_of=as_of,
        category=category,
        excluded_market=exclude_market,
        half_life_days=half_life_days,
        stats=_stats(ex),
        examples=sorted(ex, key=lambda e: (-e.weight, -e.report_id))[: max(limit, 0)],
    )
    if out.stats.n < MIN_SAMPLE:
        out.warnings.append(
            f"Only {out.stats.n} resolved forecasts known at this time: the figures are anecdotes, not a pattern."
        )
    return out
