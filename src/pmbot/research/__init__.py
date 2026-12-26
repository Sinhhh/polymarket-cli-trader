"""Research orchestration: provider selection, SQLite cache with TTLs tiered by
time-to-close, and a daily run budget (the analogue of the Kalshi bot's Octagon
credit ceiling — LLM research with web search costs real money)."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from typing import Any

from ..db import now_sec, start_of_utc_day
from ..db.repo import audit
from ..llm.providers import assert_provider_configured, current_model
from ..polymarket.types import PmMarket
from ..utils.bot_config import num_setting
from .eligibility import ResearchBlockedError, market_timing
from .types import (
    ResearchOutput,
    ResearchProvider,
    ResearchReport,
    ResearchSubject,
)


def create_research_provider(model: str | None = None) -> ResearchProvider:
    p = assert_provider_configured(model or current_model())
    if p.id == "anthropic":
        from .anthropic_research import AnthropicResearchProvider

        return AnthropicResearchProvider(p.model)
    from .openai_research import OpenAiCompatibleResearchProvider

    return OpenAiCompatibleResearchProvider(p)


def subject_from_market(m: PmMarket) -> ResearchSubject:
    return ResearchSubject(
        market_id=m.id,
        question=m.question,
        description=m.description,
        event_title=m.event_title,
        outcome_label=m.group_item_title,
        end_date=m.end_date,
        resolution_source=m.resolution_source,
        category=m.category,
        slugs=tuple(s for s in (m.slug, m.event_slug) if s),
    )


def _parse_iso(s: str) -> float | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def ttl_seconds_for_end_date(end_date: str | None, now: float | None = None) -> int:
    """Closer to resolution → news moves faster → shorter cache life."""
    max_hours = num_setting("research.max_age_hours")
    end = _parse_iso(end_date) if end_date else None
    if end is None:
        return int(max_hours * 3600)
    hours_left = (end - (time.time() if now is None else now)) / 3600
    if hours_left <= 24:
        return int(min(max_hours, 1) * 3600)
    if hours_left <= 24 * 7:
        return int(min(max_hours, 6) * 3600)
    return int(max_hours * 3600)


def _row_to_report(r: dict[str, Any], from_cache: bool) -> ResearchReport:
    raw = json.loads(r["raw_json"]) if r["raw_json"] else {}
    return ResearchReport(
        id=r["id"],
        market_id=r["market_id"],
        provider=r["provider"],
        model=r["model"],
        created_at=r["created_at"],
        expires_at=r["expires_at"],
        from_cache=from_cache,
        probability_yes=r["model_prob"],
        confidence=r["confidence"] or "low",
        evidence_grade=r["evidence_grade"] or "D",
        base_rate=raw.get("base_rate", ""),
        summary=r["summary"] or "",
        resolution_notes=raw.get("resolution_notes", ""),
        drivers=json.loads(r["drivers_json"]),
        catalysts=json.loads(r["catalysts_json"]),
        sources=json.loads(r["sources_json"]),
        # Structured fields live only in raw_json; reports made before they
        # existed simply lack them.
        probability_low=raw.get("probability_low"),
        probability_high=raw.get("probability_high"),
        method_estimates=raw.get("method_estimates") or [],
        invalidation=raw.get("invalidation") or [],
        normalization_notes=raw.get("normalization_notes") or [],
        evidence_mode=raw.get("evidence_mode"),
        web_results=raw.get("web_results"),
        unverified_sources=raw.get("unverified_sources") or [],
        evidence_grade_reported=raw.get("evidence_grade_reported"),
        research_mode=r["research_mode"] or "single",
        roles=raw.get("roles"),
        usage=raw.get("usage"),
        market_prob_at=r["market_prob_at"],
    )


def latest_report(
    db: sqlite3.Connection, market_id: str, mode: str | None = None
) -> ResearchReport | None:
    """The newest report of `mode` (default: the active research.mode). A report
    of the other mode is never returned: it would size on a different method.
    Nor is an A/B shadow report: it is only evaluated."""
    from .roles import research_mode

    r = db.execute(
        """SELECT * FROM research_reports
           WHERE market_id = ? AND COALESCE(research_mode, 'single') = ? AND shadow = 0
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (market_id, mode or research_mode()),
    ).fetchone()
    return _row_to_report(dict(r), True) if r else None


HELD_REFRESH = "held_refresh"  # research_reports.purpose


def research_runs_today(db: sqlite3.Connection) -> int:
    return int(
        db.execute(
            # Markets researched: A/B shadows are not counted (the caps count
            # them), nor what is already held, which has a daily cap of its own.
            "SELECT COUNT(*) FROM research_reports WHERE created_at >= ? AND shadow = 0"
            " AND COALESCE(purpose, '') != ?",
            (start_of_utc_day(), HELD_REFRESH),
        ).fetchone()[0]
    )


def cache_stale_reason(
    report: ResearchReport, market_prob: float | None, now: int | None = None
) -> str | None:
    """Why a cached report can no longer be trusted, or None while it is fresh.

    Time alone is not enough: a report made when the market was at 40% says little
    once the market sits at 55% — something happened that the research did not see."""
    if report.expires_at <= (now_sec() if now is None else now):
        return "expired"
    return price_move_reason(report, market_prob)


# An expired report still judges an exit this long after it was made, and never
# a buy (roadmap v0.11.1 §5.1).
EXIT_REPORT_MAX_AGE = 86_400


def exit_stale_reason(
    report: ResearchReport, market_prob: float | None, now: int | None = None
) -> str | None:
    """cache_stale_reason for a position already held."""
    now = now_sec() if now is None else now
    if report.expires_at <= now and now - report.created_at >= EXIT_REPORT_MAX_AGE:
        return "expired"
    return price_move_reason(report, market_prob)


def price_move_reason(report: ResearchReport, market_prob: float | None) -> str | None:
    """The market moved more than research.max_price_move since the report."""
    if market_prob is not None and report.market_prob_at is not None:
        moved = market_prob - report.market_prob_at
        if abs(moved) > num_setting("research.max_price_move") + 1e-9:
            return (
                f"market moved {moved * 100:+.1f}pp since the report "
                f"({report.market_prob_at * 100:.1f}% → {market_prob * 100:.1f}%)"
            )
    return None


class ResearchBudgetExceededError(Exception):
    def __init__(self, limit: float | None = None, reason: str | None = None) -> None:
        super().__init__(
            f"Daily research budget reached: {reason}. Use cached results, or raise the cap with `pmbot config`."
            if reason
            else f"Daily research budget reached ({limit:g} runs). Use cached results, or raise it: `pmbot config research.daily_limit <n>`."
        )


def daily_room(db: sqlite3.Connection, wanted: int = 1) -> tuple[int, str | None]:
    """research.daily_limit alone (markets per UTC day, whatever the mode)."""
    limit = int(num_setting("research.daily_limit"))
    n = min(wanted, max(0, limit - research_runs_today(db)))
    return n, (
        f"research.daily_limit ({limit} markets) reached" if n < wanted else None
    )


def research_budget_problem(
    db: sqlite3.Connection, provider: ResearchProvider, wanted: int = 1
) -> tuple[int, str | None]:
    """How many of `wanted` new runs today's budget allows, and why fewer (None
    if all): research.daily_limit counts markets, whatever the mode; the
    LLM-call and web-search caps count each run at its worst case."""
    from .roles import affordable_runs, research_mode

    n, why = daily_room(db, wanted)
    fit, cap_why = affordable_runs(db, provider, research_mode(), n)
    if fit < n:
        n, why = fit, cap_why
    return n, why


def run_and_store(
    db: sqlite3.Connection,
    market: PmMarket,
    provider: ResearchProvider,
    market_prob: float | None,
    *,
    purpose: str | None = None,
) -> ResearchReport:
    """One research run in the active mode, stored, with its usage recorded,
    and, if the A/B draw samples it and the caps allow, its shadow in the other
    mode. A failed run is charged its worst case (what it used is unknown).
    A run with a `purpose` (held_refresh) is marked with it and has no shadow."""
    from .ab import draw_sample, run_pair, shadow_room, store_pair
    from .roles import record_failure, research_mode

    mode = research_mode()
    quote_at = now_sec()
    sampled = (
        purpose is None
        and draw_sample()
        and shadow_room(db, provider, mode, 1, planned=1) >= 1
    )
    try:
        pr = run_pair(provider, subject_from_market(market), mode, sampled)
    except Exception as err:
        record_failure(db, market.id, mode, provider, err)
        db.commit()
        raise
    return store_pair(db, market, provider, pr, market_prob, mode, quote_at, purpose)


def get_research(
    db: sqlite3.Connection,
    market: PmMarket,
    *,
    refresh: bool = False,
    cache_only: bool = False,
    provider: ResearchProvider | None = None,
    market_prob: float | None = None,
) -> ResearchReport | None:
    """Cached report if fresh, else a new research run. A new run is refused
    (ResearchBlockedError) once the result may be public: in play, past the
    scheduled end, result proposed, closed. `refresh` does not bypass this."""
    cached = latest_report(db, market.id)
    reason = cache_stale_reason(cached, market_prob) if cached else None
    if not refresh and cached and reason is None:
        return cached
    if cache_only:
        return cached.model_copy(update={"stale_reason": reason}) if cached else None

    timing = market_timing(market)
    if not timing.research_allowed:
        raise ResearchBlockedError(market, timing)

    # The market count first: it needs no provider (and no API key).
    allowed, why = daily_room(db)
    if allowed:
        provider = provider or create_research_provider()
        allowed, why = research_budget_problem(db, provider)
    if not allowed:
        if cached:
            # Stale beats nothing; the caller shows why it is stale.
            return cached.model_copy(update={"stale_reason": reason or why})
        raise ResearchBudgetExceededError(reason=why)

    assert provider is not None
    report = run_and_store(db, market, provider, market_prob)
    if cached and reason and not refresh:
        report = report.model_copy(update={"refresh_reason": reason})
    return report


def record_quote_after(
    db: sqlite3.Connection, report_id: int | None, market_prob: float | None
) -> None:
    """The market's price once the research was done, for the report and its A/B
    shadow: the baseline it is scored against, because the model could read news
    up to then (v0.11.1 §3.4)."""
    if report_id is None or market_prob is None:
        return
    db.execute(
        "UPDATE research_reports SET market_prob_after = ?, quote_after_at = ? WHERE id = ? OR ab_pair = ?",
        (market_prob, now_sec(), report_id, report_id),
    )


def store_research(
    db: sqlite3.Connection,
    market: PmMarket,
    provider: ResearchProvider,
    out: ResearchOutput,
    market_prob: float | None,
    *,
    shadow: bool = False,
    ab_pair: int | None = None,
    quote_at: int | None = None,
    purpose: str | None = None,
) -> ResearchReport:
    """Persist one provider answer as a report (split out so scans can research on
    worker threads and write to SQLite on the main thread). A shadow is the A/B
    second report of a market: never cached, sized or alerted on."""
    created = now_sec()
    expires = created + ttl_seconds_for_end_date(market.end_date)
    if out.research_mode is None:
        out = out.model_copy(update={"research_mode": "single"})
    dump = out.model_dump()
    from ..trading.ledger import atomic
    from .evidence import raw_answers, store_evidence

    with atomic(db):  # a report never lacks the evidence it was given
        cur = db.execute(
            """INSERT INTO research_reports (market_id, slug, question, provider, model, model_prob, confidence, evidence_grade, market_prob_at,
                 summary, drivers_json, catalysts_json, sources_json, raw_json, created_at, expires_at, research_mode, shadow, ab_pair, quote_at, purpose, event_id, raw_answer, served_model)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                market.id,
                market.slug,
                market.question,
                provider.name,
                provider.model,
                out.probability_yes,
                out.confidence,
                out.evidence_grade,
                market_prob,
                out.summary,
                json.dumps(dump["drivers"]),
                json.dumps(dump["catalysts"]),
                json.dumps(dump["sources"]),
                json.dumps(dump),
                created,
                expires,
                out.research_mode,
                1 if shadow else 0,
                ab_pair,
                quote_at,
                purpose,
                market.event_id,
                raw_answers(out),
                out.served_model,
            ),
        )
        store_evidence(db, int(cur.lastrowid or 0), out)
        # The forecast event: once per new report (cache hits never get here).
        from ..history.events import forecast_payload
        from ..history.store import FORECAST, history_enabled, record_event

        if history_enabled():
            record_event(
                db,
                FORECAST,
                market.id,
                forecast_payload(
                    report_id=cur.lastrowid,
                    created_at=created,
                    market=market,
                    provider=provider.name,
                    model=provider.model,
                    out=out,
                    market_prob=market_prob,
                )
                | ({"shadow": True, "ab_pair": ab_pair} if shadow else {}),
            )
        else:
            audit(
                db,
                "RESEARCH",
                market.id,
                {
                    "provider": provider.name,
                    "model": provider.model,
                    "p": out.probability_yes,
                    "grade": out.evidence_grade,
                },
            )
    return ResearchReport(
        **dump,
        id=cur.lastrowid,
        market_id=market.id,
        provider=provider.name,
        model=provider.model,
        created_at=created,
        expires_at=expires,
        from_cache=False,
        market_prob_at=market_prob,
    )
