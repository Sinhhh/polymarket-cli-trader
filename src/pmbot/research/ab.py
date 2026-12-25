"""Paired A/B research (roadmap v0.9 §8, 0.9.1).

With research.ab_fraction > 0, each research run that happens anyway (analyze,
review --refresh, scan: markets that passed the gates) is sampled at random,
before research starts, so the sample cannot depend on the edge. A sampled
market is also researched in the other research.mode, on the same market
snapshot, with the same provider and model, right after the active-mode run.

The second report is a shadow: stored and evaluated (`backtest --mode ab`),
never returned by the cache, sized, alerted on or counted toward
research.daily_limit. It does count toward the LLM-call and web-search caps,
and it is only started when its worst case fits after the active-mode run's.
Memory is off in both modes (no prompt has it).
"""

from __future__ import annotations

import random
import sqlite3
from dataclasses import dataclass

from ..polymarket.types import PmMarket
from ..utils.bot_config import num_setting
from .roles import (
    Mode,
    affordable_runs,
    charge_kind,
    failure_text,
    record_failure,
    record_usage,
    run_research,
    worst_case,
)
from .types import (
    ResearchOutput,
    ResearchProvider,
    ResearchReport,
    ResearchSubject,
    Usage,
)

_random = random.random  # the sampling draw; tests replace it


def other_mode(mode: Mode) -> Mode:
    return "single" if mode == "roles" else "roles"


def ab_fraction() -> float:
    return min(1.0, max(0.0, num_setting("research.ab_fraction")))


def draw_sample() -> bool:
    """One random draw, made before research: sampled for a pair or not."""
    f = ab_fraction()
    return f > 0 and _random() < f


def _times(u: Usage, k: int) -> Usage:
    return Usage(llm_calls=u.llm_calls * k, web_searches=u.web_searches * k)


def shadow_room(
    db: sqlite3.Connection,
    provider: ResearchProvider,
    mode: Mode,
    sampled: int,
    planned: int,
) -> int:
    """How many of `sampled` shadow runs fit in today's caps at their worst
    case, after the `planned` active-mode runs at theirs."""
    if sampled <= 0:
        return 0
    reserved = _times(worst_case(provider, mode), planned)
    n, _ = affordable_runs(db, provider, other_mode(mode), sampled, reserved=reserved)
    return n


@dataclass
class PairResult:
    out: ResearchOutput
    sampled: bool
    shadow: ResearchOutput | None = None
    shadow_error: str | None = None


def run_pair(
    provider: ResearchProvider, subject: ResearchSubject, mode: Mode, sampled: bool
) -> PairResult:
    """The active-mode run (a failure raises: no forecast, no pair) and, when
    sampled, the shadow run in the other mode (a failure is kept: the arm is
    missing and counts against coverage)."""
    out = run_research(provider, subject, mode)
    if not sampled:
        return PairResult(out, False)
    try:
        shadow = run_research(provider, subject, other_mode(mode))
    except Exception as err:  # noqa: BLE001 — a failed shadow loses one arm only
        return PairResult(out, True, shadow_error=failure_text(err))
    return PairResult(out, True, shadow=shadow)


def store_pair(
    db: sqlite3.Connection,
    market: PmMarket,
    provider: ResearchProvider,
    pr: PairResult,
    market_prob: float | None,
    mode: Mode,
    quote_at: int | None = None,
    purpose: str | None = None,
) -> ResearchReport:
    """Store the active-mode report (returned) and, for a sampled market, the
    shadow, with what each used."""
    from . import store_research

    report = store_research(
        db,
        market,
        provider,
        pr.out,
        market_prob,
        quote_at=quote_at,
        purpose=purpose,
    )
    record_usage(
        db,
        market.id,
        mode,
        Usage.from_dict(pr.out.usage),
        report.id,
        charge_kind(pr.out),
    )
    if not pr.sampled:
        return report
    db.execute(
        "UPDATE research_reports SET ab_pair = ? WHERE id = ?", (report.id, report.id)
    )
    other = other_mode(mode)
    if pr.shadow is None:
        record_failure(
            db, market.id, other, provider, pr.shadow_error or "unknown", shadow=True
        )
        return report
    sh = store_research(
        db,
        market,
        provider,
        pr.shadow,
        market_prob,
        shadow=True,
        ab_pair=report.id,
        quote_at=quote_at,
    )
    record_usage(
        db,
        market.id,
        other,
        Usage.from_dict(pr.shadow.usage),
        sh.id,
        charge_kind(pr.shadow),
    )
    return report
