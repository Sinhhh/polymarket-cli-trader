"""Forecast evaluation (`pmbot backtest --mode forecast`): how good are pmbot's
probabilities, judged only on what was known when each was made?

The unit is a research report: one row of research_reports is one forecast.
edge_history rows that reuse a report are re-evaluations at a later price, not
new forecasts, so they are never counted again.

A forecast is scored only when all of these hold:
- the market has an outcome: a verified RESOLUTION event, else (legacy) the
  outcome label settle wrote into edge_history;
- it was made before the market closed (RESOLUTION close time), or, for legacy
  labels without a close time, before pmbot observed the resolution;
- it was made before the market's scheduled end. Research after the scheduled
  end may have seen the result (an in-play match, an announced winner), so such
  forecasts are reported apart and never scored.

The market baseline is `market_prob_after`, the price once the research was done,
else (older reports) `market_prob_at`, the price before it ran. Forecasts without one are left out of
the model-vs-market comparison and counted.

This measures forecasting skill, not trading performance: it ignores spreads,
fees, sizing, fills and exits. Good scores here do not prove the strategy makes
money, and small samples prove nothing either way."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..db import now_sec
from ..db.schema import resolution_payout
from ..history.store import FORECAST, RESOLUTION, events
from .brier import Forecast, brier_score, log_loss, skill_score, wilson
from .clusters import MIN_EVENTS, bootstrap_interval, cluster_key, market_events

MIN_SAMPLE = MIN_EVENTS  # events below which nothing is concluded about skill
MIN_BUCKET = 10  # below this, a calibration bucket or breakdown row is noise
LOG_LOSS_EPS = 1e-6

STATUSES = (
    "resolved",
    "unresolved",
    "split",
    "after_resolution",
    "in_play",
    "post_scheduled_end",
)
# Timing classes the pre-event gate lets through; anything else is not a forecast.
_PRE_EVENT_TIMING = frozenset({"PRE_EVENT", "OPEN_WINDOW", "TIMING_UNKNOWN"})


@dataclass
class ForecastRecord:
    report_id: int
    market_id: str
    slug: str | None
    created_at: int
    p: float
    p_low: float | None
    p_high: float | None
    provider: str
    model: str
    confidence: str
    evidence_grade: str | None
    category: str | None
    end_ts: int | None
    market_prob_at: float | None
    outcome: int | None  # 1 = YES, 0 = NO
    closed_ts: int | None  # actual close, when known
    resolution_observed_at: int | None
    resolution_source: str | None  # "event" | "legacy_label"
    split: bool = False  # paid 0.5 a share: nobody won, so nothing to score
    status: str = "unresolved"
    timing: str | None = (
        None  # MarketTiming status at forecast time (None: not recorded)
    )
    event_start_ts: int | None = None
    # Research mode and A/B pairing (v0.9). For roles reports: whether every role
    # ran, the hashes it depends on, and the resolution analyst's flags.
    research_mode: str = "single"
    shadow: bool = False
    ab_pair: int | None = None
    complete: bool = True
    hash_key: tuple[str | None, ...] = ()
    resolution_flags: list[dict[str, Any]] = field(default_factory=list)
    market_prob_after: float | None = None  # the market once the research was done
    event_id: str | None = None

    @property
    def market_baseline(self) -> float | None:
        """What the market is scored on: its price after the research when it was
        recorded, since the model could read news up to then (v0.11.1 §3.4)."""
        return (
            self.market_prob_at
            if self.market_prob_after is None
            else self.market_prob_after
        )

    @property
    def horizon_hours(self) -> float | None:
        return (
            (self.end_ts - self.created_at) / 3600 if self.end_ts is not None else None
        )


def _ts(iso: Any) -> int | None:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def classify(r: ForecastRecord) -> str:
    """Where a forecast stands at evaluation time. Order matters: a forecast made
    after the close is invalid whatever else is true."""
    if r.closed_ts is not None and r.created_at >= r.closed_ts:
        return "after_resolution"
    if (
        r.closed_ts is None
        and r.resolution_observed_at is not None
        and r.created_at >= r.resolution_observed_at
    ):
        return "after_resolution"
    if r.event_start_ts is not None and r.created_at >= r.event_start_ts:
        return "in_play"
    if r.timing is not None and r.timing not in _PRE_EVENT_TIMING:
        return "in_play"
    if r.end_ts is not None and r.created_at > r.end_ts:
        return "post_scheduled_end"
    if r.split:
        return "split"
    if r.outcome is None:
        return "unresolved"
    return "resolved"


def _mode_fields(
    mode: Any, shadow: Any, ab_pair: Any, raw: dict[str, Any]
) -> dict[str, Any]:
    roles = raw.get("roles") if isinstance(raw.get("roles"), dict) else None
    mode = mode or "single"
    if roles is None:
        key: tuple[str | None, ...] = (raw.get("prompt_hash"),)
        return {
            "research_mode": mode,
            "shadow": bool(shadow),
            "ab_pair": ab_pair,
            "complete": mode == "single",
            "hash_key": key,
        }
    runs = {
        x.get("role"): x.get("prompt_hash")
        for x in roles.get("runs") or []
        if isinstance(x, dict)
    }
    res = roles.get("resolution") or {}
    return {
        "research_mode": mode,
        "shadow": bool(shadow),
        "ab_pair": ab_pair,
        "complete": bool(roles.get("complete")),
        "hash_key": (
            raw.get("prompt_hash") or runs.get("researcher"),
            runs.get("resolution"),
            runs.get("adversarial"),
            roles.get("policy_hash"),
        ),
        "resolution_flags": [f for f in res.get("flags") or [] if isinstance(f, dict)],
    }


def load_forecasts(
    db: sqlite3.Connection,
    *,
    since: int | None = None,
    mode: str | None = None,
    include_shadows: bool = False,
) -> list[ForecastRecord]:
    """Every research report (one per forecast), joined with what is known about
    its market: category and scheduled end (forecast event, else the first edge
    row), and the outcome (RESOLUTION event, else the legacy edge label).
    With `mode`, only reports of that research.mode (NULL = single). A/B shadow
    reports (a second forecast of the same market at the same time) only with
    `include_shadows`."""
    meta: dict[int, dict[str, Any]] = {}
    for e in events(db, FORECAST):
        rid = e["payload"].get("report_id")
        if isinstance(rid, int):
            meta[rid] = e["payload"]
    edge_meta: dict[int, dict[str, Any]] = {}
    market_category: dict[str, str] = {}
    for row in db.execute(
        "SELECT report_id, market_id, category, end_date FROM edge_history ORDER BY timestamp ASC, id ASC"
    ).fetchall():
        if row[0] is not None:
            edge_meta.setdefault(row[0], {"category": row[2], "end_date": row[3]})
        if row[2]:
            market_category.setdefault(row[1], row[2])
    resolutions: dict[str, dict[str, Any]] = {}
    for e in events(db, RESOLUTION):
        if e["market_id"] is not None:
            resolutions.setdefault(e["market_id"], e["payload"])
    event_of = market_events(db)
    legacy = {
        row[0]: (row[1], row[2])
        for row in db.execute(
            """SELECT market_id, MAX(resolved_outcome), MIN(resolved_at) FROM edge_history
               WHERE resolved_outcome IS NOT NULL GROUP BY market_id"""
        ).fetchall()
    }

    sql = """SELECT id, market_id, slug, provider, model, model_prob, confidence, evidence_grade,
                    market_prob_at, raw_json, created_at, research_mode, shadow, ab_pair, market_prob_after, event_id
             FROM research_reports"""
    where: list[str] = [] if include_shadows else ["shadow = 0"]
    params: tuple[Any, ...] = ()
    if since is not None:
        where.append("created_at >= ?")
        params += (since,)
    if mode is not None:
        where.append("COALESCE(research_mode, 'single') = ?")
        params += (mode,)
    if where:
        sql += " WHERE " + " AND ".join(where)
    out: list[ForecastRecord] = []
    for r in db.execute(sql + " ORDER BY created_at ASC, id ASC", params).fetchall():
        rid, mid = int(r[0]), str(r[1])
        try:
            raw = json.loads(r[9]) if r[9] else {}
        except ValueError:
            raw = {}
        m = meta.get(rid) or edge_meta.get(rid) or {}
        res = resolutions.get(mid)
        payout = resolution_payout(res) if res is not None else None
        if res is not None and payout is not None:
            outcome: int | None = None if payout == 0.5 else int(payout)
            closed_ts, observed, source = (
                res.get("closed_ts"),
                res.get("observed_at"),
                "event",
            )
        elif mid in legacy:
            outcome = int(legacy[mid][0])
            closed_ts, observed, source = None, legacy[mid][1], "legacy_label"
        else:
            outcome, closed_ts, observed, source = None, None, None, None
        rec = ForecastRecord(
            report_id=rid,
            market_id=mid,
            slug=r[2],
            created_at=int(r[10]),
            p=float(r[5]),
            p_low=raw.get("probability_low"),
            p_high=raw.get("probability_high"),
            provider=r[3],
            model=r[4],
            confidence=r[6],
            evidence_grade=r[7],
            category=m.get("category") or market_category.get(mid),
            end_ts=_ts(m.get("end_date")),
            market_prob_at=r[8],
            outcome=outcome,
            closed_ts=closed_ts if isinstance(closed_ts, int) else None,
            resolution_observed_at=observed if isinstance(observed, int) else None,
            resolution_source=source,
            split=payout == 0.5,
            market_prob_after=r[14],
            event_id=r[15] or event_of.get(mid),
            timing=(m.get("timing") or {}).get("status"),
            event_start_ts=_ts((m.get("timing") or {}).get("event_start")),
            **_mode_fields(r[11], r[12], r[13], raw),
        )
        rec.status = classify(rec)
        out.append(rec)
    return out


# ── Cohorts ──────────────────────────────────────────────────────────────────
def _per_market(recs: list[ForecastRecord], pick_last: bool) -> list[ForecastRecord]:
    chosen: dict[str, ForecastRecord] = {}
    for r in sorted(recs, key=lambda x: (x.created_at, x.report_id)):
        if pick_last or r.market_id not in chosen:
            chosen[r.market_id] = r
    return list(chosen.values())


def cohorts(eligible: list[ForecastRecord]) -> dict[str, list[ForecastRecord]]:
    """first: earliest scored forecast per market; latest: the last one made before
    the cutoff (close / scheduled end); all: every distinct forecast (repeated
    markets, and markets of one event, are handled by resampling events)."""
    return {
        "first": _per_market(eligible, pick_last=False),
        "latest": _per_market(eligible, pick_last=True),
        "all": sorted(eligible, key=lambda x: (x.created_at, x.report_id)),
    }


# ── Metrics ──────────────────────────────────────────────────────────────────
@dataclass
class CohortMetrics:
    cohort: str
    n: int
    markets: int
    events: int
    brier_model: float | None
    log_loss_model: float | None
    mean_forecast: float | None
    observed_rate: float | None
    brier_model_ci: tuple[float, float] | None
    # Model vs market on the same (paired) forecasts.
    n_paired: int
    excluded_no_baseline: int
    brier_model_paired: float | None
    brier_market: float | None
    skill: float | None
    skill_ci: tuple[float, float] | None
    log_loss_model_paired: float | None
    log_loss_market: float | None


def _f(recs: Iterable[ForecastRecord]) -> list[Forecast]:
    return [Forecast(r.p, r.outcome) for r in recs if r.outcome is not None]


def _fm(recs: Iterable[ForecastRecord]) -> list[Forecast]:
    return [
        Forecast(r.market_baseline, r.outcome)
        for r in recs
        if r.outcome is not None and r.market_baseline is not None
    ]


def cluster_interval(
    recs: Iterable[ForecastRecord],
    num: Callable[[ForecastRecord], float],
    den: Callable[[ForecastRecord], float] = lambda r: 1.0,
) -> tuple[float, float] | None:
    """95% interval of Σnum / Σden, resampling whole events (eval/clusters.py)."""
    return bootstrap_interval(
        (cluster_key(r.market_id, r.event_id), num(r), den(r)) for r in recs
    )


def _sq(p: float | None, outcome: int | None) -> float:
    return ((p or 0.0) - (outcome or 0)) ** 2


def _skill_interval(paired: list[ForecastRecord]) -> tuple[float, float] | None:
    """Skill is 1 − Σ model error / Σ market error."""
    ci = cluster_interval(
        paired,
        lambda r: _sq(r.p, r.outcome),
        lambda r: _sq(r.market_baseline, r.outcome),
    )
    return None if ci is None else (1 - ci[1], 1 - ci[0])


def _events(recs: Iterable[ForecastRecord]) -> int:
    return len({cluster_key(r.market_id, r.event_id) for r in recs})


def score_cohort(name: str, recs: list[ForecastRecord]) -> CohortMetrics:
    fs = _f(recs)
    paired = [r for r in recs if r.market_baseline is not None]
    bm_p, bk = brier_score(_f(paired)), brier_score(_fm(paired))
    return CohortMetrics(
        cohort=name,
        n=len(fs),
        markets=len({r.market_id for r in recs}),
        events=_events(recs),
        brier_model=brier_score(fs),
        log_loss_model=log_loss(fs, LOG_LOSS_EPS),
        mean_forecast=sum(f.p for f in fs) / len(fs) if fs else None,
        observed_rate=sum(f.outcome for f in fs) / len(fs) if fs else None,
        brier_model_ci=cluster_interval(
            (r for r in recs if r.outcome is not None), lambda r: _sq(r.p, r.outcome)
        ),
        n_paired=len(paired),
        excluded_no_baseline=len(recs) - len(paired),
        brier_model_paired=bm_p,
        brier_market=bk,
        skill=skill_score(bm_p, bk),
        skill_ci=_skill_interval([r for r in paired if r.outcome is not None]),
        log_loss_model_paired=log_loss(_f(paired), LOG_LOSS_EPS),
        log_loss_market=log_loss(_fm(paired), LOG_LOSS_EPS),
    )


@dataclass
class CalibrationBucket:
    lo: float
    hi: float
    n: int
    markets: int
    mean_forecast: float
    observed_rate: float
    abs_error: float
    observed_ci: tuple[float, float] | None
    low_n: bool


def calibration_table(
    recs: list[ForecastRecord], buckets: int = 10
) -> list[CalibrationBucket]:
    out = []
    for i in range(buckets):
        lo, hi = i / buckets, (i + 1) / buckets
        inb = [
            r
            for r in recs
            if r.outcome is not None
            and lo <= r.p
            and (r.p <= hi if i == buckets - 1 else r.p < hi)
        ]
        if not inb:
            continue
        yes = sum(r.outcome or 0 for r in inb)
        mean_p = sum(r.p for r in inb) / len(inb)
        obs = yes / len(inb)
        out.append(
            CalibrationBucket(
                lo=lo,
                hi=hi,
                n=len(inb),
                markets=len({r.market_id for r in inb}),
                mean_forecast=mean_p,
                observed_rate=obs,
                abs_error=abs(mean_p - obs),
                observed_ci=wilson(yes, len(inb)),
                low_n=len(inb) < MIN_BUCKET,
            )
        )
    return out


@dataclass
class BreakdownRow:
    dimension: str
    key: str
    n: int
    markets: int
    brier_model: float | None
    log_loss_model: float | None
    mean_forecast: float | None
    observed_rate: float | None
    low_n: bool


def horizon_bucket(r: ForecastRecord) -> str:
    h = r.horizon_hours
    if h is None:
        return "unknown"
    if h < 24:
        return "<1d"
    if h < 24 * 7:
        return "1–7d"
    if h < 24 * 30:
        return "7–30d"
    return ">30d"


DIMENSIONS: dict[str, Callable[[ForecastRecord], str]] = {
    "category": lambda r: r.category or "Uncategorized",
    "evidence_grade": lambda r: r.evidence_grade or "?",
    "confidence": lambda r: r.confidence,
    "provider": lambda r: r.provider,
    "model": lambda r: r.model,
    "horizon": horizon_bucket,
    "timing": lambda r: r.timing or "unrecorded",
}


def breakdowns(recs: list[ForecastRecord]) -> list[BreakdownRow]:
    out = []
    for dim, key_of in DIMENSIONS.items():
        groups: dict[str, list[ForecastRecord]] = {}
        for r in recs:
            groups.setdefault(key_of(r), []).append(r)
        for key, rs in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            fs = _f(rs)
            out.append(
                BreakdownRow(
                    dimension=dim,
                    key=key,
                    n=len(fs),
                    markets=len({r.market_id for r in rs}),
                    brier_model=brier_score(fs),
                    log_loss_model=log_loss(fs, LOG_LOSS_EPS),
                    mean_forecast=sum(f.p for f in fs) / len(fs) if fs else None,
                    observed_rate=sum(f.outcome for f in fs) / len(fs) if fs else None,
                    low_n=len(fs) < MIN_BUCKET,
                )
            )
    return out


@dataclass
class RangeCohort:
    width: str
    n: int
    markets: int
    mean_low: float
    mean_forecast: float
    mean_high: float
    observed_rate: float
    observed_ci: tuple[float, float] | None
    observed_within_mean_range: bool
    low_n: bool


@dataclass
class RangeDiagnostics:
    with_range: int
    without_range: int  # legacy reports
    mean_width: float | None
    cohorts: list[RangeCohort] = field(default_factory=list)
    note: str = (
        "The range is a plausible range, not a calibrated interval: one outcome is never "
        "checked against one range. Cohorts compare the observed YES rate with the "
        "average range; this is a diagnostic, not a coverage rate."
    )


def _width_bucket(w: float) -> str:
    if w < 0.1 - 1e-9:
        return "<10pp"
    if w <= 0.2 + 1e-9:
        return "10–20pp"
    return ">20pp"


def range_diagnostics(recs: list[ForecastRecord]) -> RangeDiagnostics:
    ranged = [r for r in recs if r.p_low is not None and r.p_high is not None]
    d = RangeDiagnostics(
        with_range=len(ranged),
        without_range=len(recs) - len(ranged),
        mean_width=(
            sum((r.p_high or 0) - (r.p_low or 0) for r in ranged) / len(ranged)
            if ranged
            else None
        ),
    )
    groups: dict[str, list[ForecastRecord]] = {}
    for r in ranged:
        groups.setdefault(_width_bucket((r.p_high or 0) - (r.p_low or 0)), []).append(r)
    for width in ("<10pp", "10–20pp", ">20pp"):
        rs = [r for r in groups.get(width, []) if r.outcome is not None]
        if not rs:
            continue
        yes = sum(r.outcome or 0 for r in rs)
        lo = sum(r.p_low or 0 for r in rs) / len(rs)
        hi = sum(r.p_high or 0 for r in rs) / len(rs)
        obs = yes / len(rs)
        d.cohorts.append(
            RangeCohort(
                width=width,
                n=len(rs),
                markets=len({r.market_id for r in rs}),
                mean_low=lo,
                mean_forecast=sum(r.p for r in rs) / len(rs),
                mean_high=hi,
                observed_rate=obs,
                observed_ci=wilson(yes, len(rs)),
                observed_within_mean_range=lo <= obs <= hi,
                low_n=len(rs) < MIN_BUCKET,
            )
        )
    return d


@dataclass
class Overview:
    window_days: float
    total_forecasts: int
    unique_markets: int
    unique_events: int
    resolved: int
    unresolved: int
    excluded_after_resolution: int
    excluded_post_scheduled_end: int
    legacy_outcome_labels: int  # outcome from edge history, no recorded close time
    without_market_baseline: int
    # Scored forecasts by the market price they are compared with.
    baseline_after_research: int
    baseline_before_research: int
    excluded_in_play: int = 0  # made after the event started or with a result pending
    excluded_split: int = 0  # the market paid 0.5 a share


@dataclass
class ForecastEvaluation:
    overview: Overview
    metrics: list[CohortMetrics]
    calibration_cohort: str
    calibration: list[CalibrationBucket]
    breakdowns: list[BreakdownRow]
    ranges: RangeDiagnostics
    warnings: list[str]
    records: list[ForecastRecord] = field(default_factory=list)


def evaluate_forecasts(db: sqlite3.Connection, *, days: float) -> ForecastEvaluation:
    # Only the active research.mode: the two modes are never pooled silently
    # (roadmap v0.9 §6). Their paired comparison is 0.9.1.
    from ..research.roles import research_mode

    mode = research_mode()
    since = int(now_sec() - days * 86_400)
    recs = load_forecasts(db, since=since, mode=mode)
    other = int(
        db.execute(
            "SELECT COUNT(*) FROM research_reports WHERE created_at >= ? AND shadow = 0 AND COALESCE(research_mode, 'single') != ?",
            (since, mode),
        ).fetchone()[0]
    )
    eligible = [r for r in recs if r.status == "resolved"]
    groups = cohorts(eligible)
    first = groups["first"]
    count = {s: sum(1 for r in recs if r.status == s) for s in STATUSES}
    overview = Overview(
        window_days=days,
        total_forecasts=len(recs),
        unique_markets=len({r.market_id for r in recs}),
        unique_events=_events(recs),
        resolved=count["resolved"],
        unresolved=count["unresolved"],
        excluded_after_resolution=count["after_resolution"],
        excluded_post_scheduled_end=count["post_scheduled_end"],
        legacy_outcome_labels=sum(
            1 for r in eligible if r.resolution_source == "legacy_label"
        ),
        without_market_baseline=sum(1 for r in eligible if r.market_baseline is None),
        baseline_after_research=sum(
            1 for r in eligible if r.market_prob_after is not None
        ),
        baseline_before_research=sum(
            1
            for r in eligible
            if r.market_prob_after is None and r.market_prob_at is not None
        ),
        excluded_in_play=count["in_play"],
        excluded_split=count["split"],
    )
    cal = calibration_table(first)
    warnings: list[str] = []
    if other:
        warnings.append(
            f"Only research.mode={mode} reports are scored: {other} report(s) of the other mode "
            "in this window are not included (the modes are never pooled)."
        )
    if _events(first) < MIN_SAMPLE:
        warnings.append(
            f"Only {_events(first)} resolved event(s), {len(first)} market(s): too few to judge skill "
            f"(need {MIN_SAMPLE}+ events), so no interval is given. Treat every number below as anecdotal."
        )
    first_metrics = score_cohort("first", first)
    ci = first_metrics.skill_ci
    if ci is not None and ci[0] <= 0 <= ci[1]:
        warnings.append(
            f"Skill vs the market is not distinguishable from zero (95% CI {ci[0] * 100:+.0f}% to "
            f"{ci[1] * 100:+.0f}%): no evidence yet that the model beats the market."
        )
    if any(b.low_n for b in cal):
        warnings.append(
            f"Calibration buckets with fewer than {MIN_BUCKET} forecasts are noise."
        )
    if overview.excluded_post_scheduled_end:
        warnings.append(
            f"{overview.excluded_post_scheduled_end} forecast(s) made after the market's scheduled end "
            "were not scored: research may have seen the result."
        )
    if overview.excluded_in_play:
        warnings.append(
            f"{overview.excluded_in_play} forecast(s) made after the event started (or with a result "
            "pending) were not scored: research may have seen the result."
        )
    if overview.excluded_after_resolution:
        warnings.append(
            f"{overview.excluded_after_resolution} forecast(s) made after the market closed were not scored."
        )
    if overview.legacy_outcome_labels:
        warnings.append(
            f"{overview.legacy_outcome_labels} outcome(s) come from legacy edge labels without a recorded "
            "close time; `pmbot settle` records verified outcomes from now on."
        )
    if overview.without_market_baseline:
        warnings.append(
            f"{overview.without_market_baseline} scored forecast(s) have no market price at forecast time "
            "and are left out of the model-vs-market comparison."
        )
    return ForecastEvaluation(
        overview=overview,
        metrics=[
            first_metrics if name == "first" else score_cohort(name, rs)
            for name, rs in groups.items()
        ],
        calibration_cohort="first",
        calibration=cal,
        breakdowns=breakdowns(first),
        ranges=range_diagnostics(first),
        warnings=warnings,
        records=recs,
    )


CSV_COLUMNS = (
    "report_id",
    "market_id",
    "slug",
    "created_at",
    "status",
    "p",
    "p_low",
    "p_high",
    "market_prob_at",
    "outcome",
    "closed_ts",
    "resolution_source",
    "category",
    "evidence_grade",
    "confidence",
    "provider",
    "model",
    "horizon_hours",
    "timing",
    "market_prob_after",
    "event_id",
)


def csv_rows(ev: ForecastEvaluation) -> list[list[Any]]:
    rows = []
    for r in ev.records:
        vals = {c: getattr(r, c) for c in CSV_COLUMNS}
        rows.append(["" if vals[c] is None else vals[c] for c in CSV_COLUMNS])
    return rows
