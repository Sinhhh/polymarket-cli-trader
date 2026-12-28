"""Payloads for the historical events. Each payload is built from an explicit list
of fields — never by dumping config, environment or provider objects — so no
credential can end up in a record.

Point-in-time rule: every decision-like event records `decision_at` and
`data_at` (the newest local observation it used) and sets `pit_ok` to
`data_at <= decision_at`. Replays must skip events where it is false."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

from ..db import now_sec
from ..polymarket.types import PmMarket
from ..research.eligibility import market_timing
from ..research.evidence import url_match
from ..research.roles import roles_summary
from ..research.types import ResearchOutput, ResearchReport
from .snapshots import latest_data_time, market_quote
from .store import (
    DECISION,
    RESOLUTION,
    SCAN_SIGNAL,
    events,
    record_event,
    record_event_id,
)
from .versions import (
    DECISION_SETTING_PREFIXES,
    config_hash,
    config_snapshot,
    role_hashes,
    version_info,
)

if TYPE_CHECKING:
    from ..commands.analyze import AnalyzeData


def _ts(iso: str | None) -> int | None:
    if not iso:
        return None
    from datetime import datetime

    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def forecast_payload(
    *,
    report_id: int | None,
    created_at: int,
    market: PmMarket,
    provider: str,
    model: str,
    out: ResearchOutput,
    market_prob: float | None,
) -> dict[str, Any]:
    """The RESEARCH (forecast) event: written once per new research report. The
    full report stays in research_reports; this is the compact, versioned index."""
    end_ts = _ts(market.end_date)
    return {
        # Keys kept from the original RESEARCH audit payload.
        "provider": provider,
        "model": model,
        "p": out.probability_yes,
        "grade": out.evidence_grade,
        # Added for evaluation.
        "report_id": report_id,
        "served_model": out.served_model,
        "created_at": created_at,
        "event_id": market.event_id,
        "category": market.category,
        "end_date": market.end_date,
        "horizon_hours": (end_ts - created_at) / 3600 if end_ts is not None else None,
        "market_prob_at": market_prob,
        "p_low": out.probability_low,
        "p_high": out.probability_high,
        "methods": [
            {"method": me.method, "p": me.probability} for me in out.method_estimates
        ],
        "confidence": out.confidence,
        "normalization_notes": list(out.normalization_notes),
        # Checked in Python (research/evidence.py), None before it existed.
        "evidence": {
            "grade": out.evidence_grade,
            "grade_reported": out.evidence_grade_reported,
            "mode": out.evidence_mode,
            "web_results": out.web_results,
            "unverified_sources": len(out.unverified_sources),
            "search_cuts": out.search_cuts,
            **url_match(out),
        },
        # Multi-role research (v0.9): the mode, what the extra roles returned and
        # every hash the report depends on; usage of the run.
        "research_mode": out.research_mode or "single",
        "roles": roles_summary(out),
        "role_hashes": role_hashes() if out.research_mode == "roles" else None,
        "usage": out.usage,
        # Timing class at forecast time: only PRE_EVENT / OPEN_WINDOW forecasts are
        # the main evaluation cohort (the gate refuses the rest before research).
        "timing": market_timing(market, created_at).to_dict(),
        # What the researcher was given besides the search results. The criteria can
        # be amended later, and then nobody could tell which ones a forecast read.
        "market_text": {
            "question": market.question,
            "event_title": market.event_title,
            "outcome_label": market.group_item_title,
            "description": market.description,
            "category": market.category,
            "end_date": market.end_date,
            "resolution_source": market.resolution_source,
            "today": out.asked_on,
        },
        "versions": version_info(),
    }


def _kelly_view(d: AnalyzeData) -> dict[str, Any] | None:
    k = d.kelly
    if k is None:
        return None
    from ..utils.bot_config import num_setting

    return {
        "side": k.side,
        "entry_price": k.entry_price,
        "pricing_source": k.pricing_source,
        "best_ask": k.best_ask,
        "execution_vwap": k.entry_price if k.pricing_source == "clob" else None,
        "limit_price": k.limit_price,
        "gamma_ask": k.gamma_ask,
        "gamma_clob_gap": (
            round(k.best_ask - k.gamma_ask, 6)
            if k.best_ask is not None and k.gamma_ask is not None
            else None
        ),
        "full_kelly_shares": k.full_kelly_shares,
        "levels_used": k.levels_used,
        "depth_limited": k.depth_limited,
        "mandate_capped": k.mandate_capped,
        # Net Kelly (v0.5): executable_edge is net of the estimated taker fee;
        # earlier decisions recorded it gross (no edge_basis).
        "edge_basis": "net",
        "executable_edge": k.executable_edge,
        "gross_edge": k.gross_edge,
        "fee": k.fee,
        "fee_per_share": k.fee_per_share,
        "fee_source": k.fee_source,
        "raw_fraction": k.fraction,
        "multiplier": k.multiplier,
        "multiplier_reasons": list(k.multiplier_reasons),
        "liquidity_adjusted": k.liquidity_adjusted,
        "liquidity_haircut": (
            num_setting("risk.liquidity_haircut") if k.liquidity_adjusted else 1.0
        ),
        "adjusted_fraction": k.adjusted_fraction,
        "shares": k.shares,
        "dollars": k.dollars,
        "bankroll": k.bankroll,
        "skipped_reason": k.skipped_reason,
        "conservative_edge": k.conservative_edge,
    }


def decision_payload(
    d: AnalyzeData,
    *,
    source: str,
    paper: bool,
    quote: dict[str, Any],
    books: dict[str, dict[str, Any]],
    snapshot_id: str | None,
    decision_at: int,
) -> dict[str, Any]:
    r, m = d.report, d.market
    data_at = latest_data_time(quote, books)
    cfg = config_snapshot(DECISION_SETTING_PREFIXES)
    gate = d.risk_gate
    return {
        "source": source,
        "mode": "paper" if paper else "live",
        "decision_at": decision_at,
        "data_at": data_at,
        "pit_ok": data_at is None or data_at <= decision_at,
        "report_id": r.id,
        "report_created_at": r.created_at,
        "report_from_cache": r.from_cache,
        "report_stale_reason": r.stale_reason,
        "provider": r.provider,
        "model": r.model,
        "market": {
            "id": m.id,
            "slug": m.slug,
            "category": m.category,
            "event_id": m.event_id,
            "neg_risk": m.neg_risk,
            "fee_schedule": m.fee.to_json() if m.fee is not None else None,
            "end_date": m.end_date,
            "event_start": m.event_start,
        },
        "timing": d.timing,
        "quote": quote,
        "snapshot_id": snapshot_id,
        "book_status": {side: b.get("status") for side, b in books.items()},
        "model_prob": r.probability_yes,
        "p_low": r.probability_low,
        "p_high": r.probability_high,
        "market_prob": d.edge.market_prob if d.edge else None,
        "edge": d.edge.edge if d.edge else None,
        "net_edge": d.edge.net_edge if d.edge else None,
        "kelly": _kelly_view(d),
        "kelly_net": d.net_edge.to_dict() if d.net_edge else None,
        "risk_gate": (
            {
                "passed": gate.passed,
                "failed": [
                    {"name": ch.name, "reason": ch.reason}
                    for ch in gate.checks
                    if not ch.passed
                ],
            }
            if gate
            else None
        ),
        "bankroll": {"available": d.bankroll.available, "source": d.bankroll.source},
        "warnings": list(d.warnings),
        "versions": version_info(),
        "config": cfg,
        "config_hash": config_hash(cfg),
    }


def record_decision(
    db: sqlite3.Connection, d: AnalyzeData, **kw: Any
) -> tuple[int | None, str | None]:
    """Returns (event id, error)."""
    return record_event_id(db, DECISION, d.market.id, decision_payload(d, **kw))


def record_scan_signal(
    db: sqlite3.Connection,
    m: PmMarket,
    report: ResearchReport,
    *,
    market_prob: float,
    edge: float,
    observed_by: int,
) -> str | None:
    quote = market_quote(m, observed_by)
    decision_at = now_sec()
    return record_event(
        db,
        SCAN_SIGNAL,
        m.id,
        {
            "decision_at": decision_at,
            "data_at": observed_by,
            "pit_ok": observed_by <= decision_at,
            "report_id": report.id,
            "report_created_at": report.created_at,
            "report_from_cache": report.from_cache,
            "provider": report.provider,
            "model": report.model,
            "category": m.category,
            "model_prob": report.probability_yes,
            "market_prob": market_prob,
            "edge": edge,
            "quote": quote,
            "versions": version_info(),
        },
    )


# ── Resolution ───────────────────────────────────────────────────────────────
VERIFIED_UMA = frozenset({"resolved", "settled"})


def resolution_verification(m: PmMarket) -> str:
    """'verified' when the exchange itself says the market is resolved; otherwise
    the outcome rests on closed-market prices alone and is not recorded."""
    if m.closed and (
        (m.uma_resolution_status or "") in VERIFIED_UMA
        or m.resolution_status == "resolved"
    ):
        return "verified"
    return "unverified"


def outcome_label(payout_yes: float | None) -> str:
    if payout_yes is None:
        return ""
    return "SPLIT" if payout_yes == 0.5 else "YES" if payout_yes else "NO"


def resolution_recorded(db: sqlite3.Connection, market_id: str) -> bool:
    return bool(events(db, RESOLUTION, market_id))


def record_resolution(
    db: sqlite3.Connection, m: PmMarket, payout_yes: float
) -> str | None:
    """Record a verified outcome once per market: what one YES share paid (1, 0,
    or 0.5 for a split, which nobody won). Keeps the actual close time
    apart from the time pmbot learned of it (`observed_at`)."""
    if resolution_verification(m) != "verified":
        return "unverified"
    if resolution_recorded(db, m.id):
        return "duplicate"
    yes_won = None if payout_yes == 0.5 else bool(payout_yes)
    return record_event(
        db,
        RESOLUTION,
        m.id,
        {
            "outcome": outcome_label(payout_yes),
            "payout_yes": float(payout_yes),
            "yes_won": yes_won,
            "closed_time": m.closed_time,
            "closed_ts": _ts(m.closed_time),
            "observed_at": now_sec(),
            "source": "polymarket-gamma",
            "verification": "verified",
            "resolution_status": m.resolution_status,
            "uma_resolution_status": m.uma_resolution_status,
            "yes_price": m.yes.price,
            "no_price": m.no.price,
            "event_id": m.event_id,
            "category": m.category,
            "end_date": m.end_date,
        },
    )
