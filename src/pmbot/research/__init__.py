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
from .types import ResearchOutput, ResearchProvider, ResearchReport, ResearchSubject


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
        market_prob_at=r["market_prob_at"],
    )


def latest_report(db: sqlite3.Connection, market_id: str) -> ResearchReport | None:
    r = db.execute(
        "SELECT * FROM research_reports WHERE market_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
        (market_id,),
    ).fetchone()
    return _row_to_report(dict(r), True) if r else None


def research_runs_today(db: sqlite3.Connection) -> int:
    return int(
        db.execute(
            "SELECT COUNT(*) FROM research_reports WHERE created_at >= ?",
            (start_of_utc_day(),),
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
    if market_prob is not None and report.market_prob_at is not None:
        moved = market_prob - report.market_prob_at
        if abs(moved) > num_setting("research.max_price_move") + 1e-9:
            return (
                f"market moved {moved * 100:+.1f}pp since the report "
                f"({report.market_prob_at * 100:.1f}% → {market_prob * 100:.1f}%)"
            )
    return None


class ResearchBudgetExceededError(Exception):
    def __init__(self, limit: float) -> None:
        super().__init__(
            f"Daily research budget reached ({limit:g} runs). Use cached results, or raise it: `pmbot config research.daily_limit <n>`."
        )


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

    limit = num_setting("research.daily_limit")
    if research_runs_today(db) >= limit:
        if cached:
            # Stale beats nothing; the caller shows why it is stale.
            return cached.model_copy(update={"stale_reason": reason})
        raise ResearchBudgetExceededError(limit)

    provider = provider or create_research_provider()
    out = provider.research(subject_from_market(market))
    report = store_research(db, market, provider, out, market_prob)
    if cached and reason and not refresh:
        report = report.model_copy(update={"refresh_reason": reason})
    return report


def store_research(
    db: sqlite3.Connection,
    market: PmMarket,
    provider: ResearchProvider,
    out: ResearchOutput,
    market_prob: float | None,
) -> ResearchReport:
    """Persist one provider answer as a report (split out so scans can research on
    worker threads and write to SQLite on the main thread)."""
    created = now_sec()
    expires = created + ttl_seconds_for_end_date(market.end_date)
    dump = out.model_dump()
    cur = db.execute(
        """INSERT INTO research_reports (market_id, slug, question, provider, model, model_prob, confidence, evidence_grade, market_prob_at,
             summary, drivers_json, catalysts_json, sources_json, raw_json, created_at, expires_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
        ),
    )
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
            ),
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
