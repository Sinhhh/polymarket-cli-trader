from __future__ import annotations

import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

from ..cli.parse_args import ParsedArgs
from ..db import now_sec
from ..db.repo import insert_alert, latest_edges
from ..eval.clusters import cluster_key
from ..history.events import record_scan_signal
from ..history.store import history_enabled
from ..polymarket.categories import OTHER, no_entry_reason
from ..polymarket.fresh import fresh_markets
from ..polymarket.normalize import is_tradable, market_probability
from ..polymarket.public import list_top_markets
from ..polymarket.types import PmMarket
from ..research import (
    cache_stale_reason,
    create_research_provider,
    daily_room,
    latest_report,
    record_quote_after,
    research_budget_problem,
    subject_from_market,
)
from ..research.ab import draw_sample, run_pair, shadow_room, store_pair
from ..research.account import account_problem
from ..research.anchoring import market_odds_mentions
from ..research.busy import BUSY, Patience, ProviderBusy
from ..research.edge import alert_fee_class, compute_edge, record_edge
from ..research.eligibility import market_timing
from ..research.roles import (
    record_blocked,
    record_failure,
    record_not_started,
    research_mode,
)
from ..research.types import ResearchReport
from ..utils.bot_config import num_setting
from ..utils.fmt import (
    Column,
    c,
    fmt_compact,
    fmt_date,
    fmt_edge,
    fmt_pct,
    format_table,
)
from .types import CommandResult


@dataclass
class ScanRow:
    market_id: str
    slug: str | None
    question: str
    category: str | None
    end_date: str | None
    volume_24h: float
    model_prob: float
    market_prob: float
    edge: float
    confidence: str
    evidence_grade: str
    cached: bool
    market_odds_mentions: list[str]
    # Edge left after the estimated taker fee at the market price; None when the
    # fee schedule is unknown. The filter and the sort use the gross edge.
    net_edge: float | None = None
    # Why the cached report is no longer valid (expired, or the market moved
    # since): shown for reference only, never alerted or recorded as a signal.
    stale: str | None = None
    report_id: int | None = None


@dataclass
class ScanResult:
    scanned: int
    researched: int = 0
    skipped: list[dict[str, str]] = field(default_factory=list)
    rows: list[ScanRow] = field(default_factory=list)
    budget_exhausted: bool = False
    # Why research stopped for this scan (an account error), or None.
    research_blocked: str | None = None
    # Markets left alone because the provider was busy.
    not_started: int = 0
    # Markets left out because their tags could not be read.
    untagged: int = 0
    # Where the fetched markets went, each counted once (`_funnel`), and the
    # categories of the eligible ones.
    funnel: dict[str, int] = field(default_factory=dict)
    categories: dict[str, int] = field(default_factory=dict)
    # The candidate markets by id, for the runtime's entries (roadmap v0.11).
    markets: dict[str, PmMarket] = field(
        default_factory=dict, repr=False, metadata={"json": False}
    )


def _matches_category(m: PmMarket, category: str | None) -> bool:
    if not category:
        return True
    cat = category.lower()
    return cat in (m.category or "").lower() or any(cat in t.lower() for t in m.tags)


def run_scan(
    db: sqlite3.Connection,
    *,
    limit: int,
    min_edge: float,
    min_liquidity: float,
    closing_within_days: float | None = None,
    category: str | None = None,
    cache_only: bool = False,
    concurrency: int = 3,
    on_progress: Callable[[str], None] | None = None,
    patience: Patience | None = None,
) -> ScanResult:
    """Scan the most active markets: research each (cache first), compute edge,
    persist it, and raise alerts above alerts.min_edge. Research runs are capped by
    research.daily_limit — past the budget the scan uses cached reports only. A
    busy provider is waited for; `patience` is what the runtime's cycle already
    knows about it.

    Provider calls run on worker threads; every SQLite read/write stays on this thread.
    """
    end_max = (
        time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(time.time() + closing_within_days * 86_400),
        )
        if closing_within_days is not None
        else None
    )
    candidates = []
    blocked: list[dict[str, str]] = []
    # Counted in the order of the checks: a market falls at the first it fails.
    funnel = dict.fromkeys(
        (
            "fetched",
            "not_tradable",
            "other_category",
            "price",
            "timing",
            "crypto_price",
            "untagged",
        ),
        0,
    )
    gate_now = now_sec()
    for m in list_top_markets(
        limit=limit * 2, min_liquidity=min_liquidity, end_date_max=end_max
    ):
        funnel["fetched"] += 1
        p = market_probability(m)
        if not is_tradable(m):
            funnel["not_tradable"] += 1
            continue
        if not _matches_category(m, category):
            funnel["other_category"] += 1
            continue
        # Near-certain markets have no room for edge.
        if p is None or not 0.03 <= p <= 0.97:
            funnel["price"] += 1
            continue
        # Pre-event gate: no research, and no edge from an older report, once
        # the result may be public (in play, past the end, result proposed).
        timing = market_timing(m, gate_now)
        if not timing.research_allowed:
            funnel["timing"] += 1
            blocked.append(
                {
                    "market": m.slug or m.id,
                    "reason": f"{timing.status}: {timing.reason}",
                }
            )
            continue
        # Before research, so that it costs nothing and takes no place.
        if why := no_entry_reason(m.asks_crypto_price):
            funnel["untagged" if m.asks_crypto_price is None else "crypto_price"] += 1
            blocked.append({"market": m.slug or m.id, "reason": why})
            continue
        candidates.append(m)
    funnel["over_limit"] = max(0, len(candidates) - limit)
    candidates = candidates[:limit]
    funnel |= {
        "eligible": len(candidates),
        "events": len({cluster_key(m.id, m.event_id) for m in candidates}),
        "fresh_report": 0,
        "over_budget": 0,
    }
    observed_by = now_sec()  # the quotes below were fetched by now
    record = history_enabled()
    result = ScanResult(
        scanned=len(candidates),
        skipped=blocked,
        untagged=funnel["untagged"],
        funnel=funnel,
        categories=dict(Counter(m.category or OTHER for m in candidates).most_common()),
        markets={m.id: m for m in candidates},
    )

    fresh_ids: set[str] = set()  # researched now: priced on a second read
    reports: dict[str, ResearchReport] = {}
    stale: dict[str, str] = {}
    to_research: list[PmMarket] = []
    for m in candidates:
        cached = latest_report(db, m.id)
        # A report goes stale when it expires or the market has moved since it
        # was made. Without new research (--dry-run, or the budget is spent) a
        # stale one is still shown, marked, but it raises no alert.
        why = cache_stale_reason(cached, market_probability(m)) if cached else None
        if cached and why is None:
            reports[m.id] = cached
            funnel["fresh_report"] += 1
        elif not cache_only:
            to_research.append(m)
        elif cached and why:
            reports[m.id], stale[m.id] = cached, why
        else:
            result.skipped.append(
                {"market": m.slug or m.id, "reason": "no cached research"}
            )

    # The market count first: it needs no provider (and no API key).
    budget, budget_why = daily_room(db, len(to_research))
    provider = create_research_provider() if budget else None
    if provider:
        budget, budget_why = research_budget_problem(db, provider, budget)
    if provider is not None and patience is not None:
        provider.patience = patience  # type: ignore[attr-defined]
    patience = patience or getattr(provider, "patience", None) or Patience()
    # A free check before any research call: an account error blocks every run
    # alike, so none is started (other errors are left to the runs themselves).
    preflight = getattr(provider, "preflight", None)
    if provider and budget and preflight and not patience.gave_up:
        try:
            preflight()
        except Exception as err:  # noqa: BLE001
            reason = account_problem(err)
            if reason:
                record_blocked(db, provider, reason)
                result.research_blocked = reason
                budget, budget_why = 0, f"research blocked: {reason}"
        if budget < len(to_research) and budget_why is None:
            budget_why = daily_room(db, len(to_research))[1]
    if budget and patience.gave_up:
        result.not_started, budget, budget_why = budget, 0, BUSY
    if len(to_research) > budget:
        result.budget_exhausted = (
            result.research_blocked is None and not result.not_started
        )
        if result.budget_exhausted:
            funnel["over_budget"] = len(to_research) - budget
        for m in to_research[budget:]:
            old = latest_report(db, m.id)
            if old:
                reports[m.id] = old
                stale[m.id] = (
                    cache_stale_reason(old, market_probability(m))
                    or budget_why
                    or "research budget reached"
                )
            else:
                result.skipped.append(
                    {
                        "market": m.slug or m.id,
                        "reason": budget_why or "research budget reached",
                    }
                )
        to_research = to_research[:budget]

    if to_research and provider:
        mode = research_mode()
        # A/B: the draw is made before research, per market; shadows are only
        # started when their worst case fits after every planned run's.
        drawn = [m.id for m in to_research if draw_sample()]
        room = shadow_room(db, provider, mode, len(drawn), planned=len(to_research))
        sampled = set(drawn[:room])
        stop = threading.Event()  # set by the first account error

        def research_one(m: PmMarket) -> Any:
            if stop.is_set() or patience.gave_up:
                return None  # not started: research is blocked, or the provider busy
            try:
                return run_pair(provider, subject_from_market(m), mode, m.id in sampled)
            except Exception as err:
                if account_problem(err):
                    stop.set()
                raise

        not_started: list[PmMarket] = []
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            futures = {pool.submit(research_one, m): m for m in to_research}
            for fut in as_completed(futures):
                m = futures[fut]
                try:
                    pr = fut.result()
                except (
                    Exception
                ) as err:  # noqa: BLE001 — one failed market must not sink the scan
                    if isinstance(err, ProviderBusy) and not err.started:
                        not_started.append(m)
                        continue
                    why_blocked = record_failure(db, m.id, mode, provider, err)
                    result.skipped.append(
                        {"market": m.slug or m.id, "reason": str(err)[:120]}
                    )
                    # An account error fails every run alike: start no more.
                    if why_blocked and result.research_blocked is None:
                        result.research_blocked = why_blocked
                        record_blocked(db, provider, why_blocked)
                    continue
                if pr is None:
                    not_started.append(m)
                    continue
                reports[m.id] = store_pair(
                    db, m, provider, pr, market_probability(m), mode, observed_by
                )
                fresh_ids.add(m.id)
                result.researched += 1
        if result.research_blocked is None:
            result.not_started = len(not_started)
        for m in not_started:
            result.skipped.append(
                {
                    "market": m.slug or m.id,
                    "reason": (
                        f"research blocked: {result.research_blocked}"
                        if result.research_blocked
                        else BUSY
                    ),
                }
            )
    if result.not_started and provider:
        record_not_started(db, provider, result.not_started)

    # Research takes minutes. What it found is priced on the market as it is now,
    # and without a new quote there is no edge, no alert and no entry (§3.1).
    reread = fresh_markets(sorted(fresh_ids))
    reread_by = now_sec()
    for m in candidates:
        r = reports.get(m.id)
        if not r:
            continue
        if m.id in fresh_ids:
            now_m = reread.markets.get(m.id)
            now_t = market_timing(now_m) if now_m else None
            if now_m is None or (now_t and not now_t.research_allowed):
                result.markets.pop(m.id)
                result.skipped.append(
                    {
                        "market": m.slug or m.id,
                        "reason": (
                            f"{now_t.status}: {now_t.reason}"
                            if now_t
                            else f"no quote after the research ({reread.error or 'not returned'})"
                        ),
                    }
                )
                continue
            m = result.markets[m.id] = now_m
            record_quote_after(db, r.id, market_probability(m))
            why = cache_stale_reason(r, market_probability(m))
            if why:
                stale[m.id] = why
        edge = compute_edge(m, r.probability_yes, r.evidence_grade)
        if not edge:
            result.skipped.append({"market": m.slug or m.id, "reason": "no price"})
            continue
        if m.id not in stale:
            # A stale report is not the model's view now: it is neither an edge
            # observation nor a scan signal.
            record_edge(db, m, edge, r.id)
        # A candidate that passes the edge filter is a scan signal worth keeping,
        # with the Gamma quote it was priced from (no extra API calls).
        if record and m.id not in stale and abs(edge.edge) >= min_edge:
            record_scan_signal(
                db,
                m,
                r,
                market_prob=edge.market_prob,
                edge=edge.edge,
                observed_by=reread_by if m.id in fresh_ids else observed_by,
            )
        result.rows.append(
            ScanRow(
                market_id=m.id,
                slug=m.slug,
                question=m.question,
                category=m.category,
                end_date=m.end_date,
                volume_24h=m.volume_24h,
                model_prob=edge.model_prob,
                market_prob=edge.market_prob,
                edge=edge.edge,
                confidence=edge.confidence,
                evidence_grade=r.evidence_grade,
                cached=r.from_cache,
                market_odds_mentions=market_odds_mentions(r),
                net_edge=edge.net_edge,
                stale=stale.get(m.id),
                report_id=r.id,
            )
        )
        if on_progress:
            on_progress(
                f"{'·' if r.from_cache else '✓'} {m.question[:70]}  {fmt_edge(edge.edge)}"
            )

    alert_min = num_setting("alerts.min_edge")
    max_edge = num_setting("risk.max_edge")
    for row in result.rows:
        if (
            row.stale is None
            and abs(row.edge) >= alert_min
            and row.evidence_grade != "D"
            and abs(row.edge) <= max_edge
        ):
            insert_alert(
                db,
                {
                    "market_id": row.market_id,
                    "slug": row.slug,
                    "question": row.question,
                    "edge": row.edge,
                    "model_prob": row.model_prob,
                    "market_prob": row.market_prob,
                    "confidence": row.confidence,
                    "net_edge": row.net_edge,
                    "fee_class": alert_fee_class(row.edge, row.net_edge, alert_min),
                },
            )
    result.rows = sorted(
        (x for x in result.rows if abs(x.edge) >= min_edge), key=lambda x: -abs(x.edge)
    )
    return result


def render_scan(r: ScanResult) -> str:
    max_edge = num_setting("risk.max_edge")
    lines = [
        f"{c.bold('Edge scan')} — {r.scanned} markets, {r.researched} freshly researched, {len(r.rows)} above threshold"
    ]
    if r.research_blocked:
        lines.append(
            c.red(
                f"Research blocked: {r.research_blocked}. No more research this scan; "
                "markets used cached reports only."
            )
        )
    if r.not_started:
        lines.append(
            c.yellow(
                f"The LLM provider is busy: {r.not_started} market(s) not researched. "
                "Try again later."
            )
        )
    if r.untagged:
        lines.append(
            c.yellow(
                f"{r.untagged} market(s) left out: Polymarket gave no usable tags."
            )
        )
    if r.budget_exhausted:
        lines.append(
            c.yellow(
                "Daily research budget reached — remaining markets used cached reports only."
            )
        )
    n_stale = sum(1 for x in r.rows if x.stale)
    if n_stale:
        lines.append(
            c.yellow(
                f"{n_stale} row(s) use a stale report (expired, or the market moved since): "
                "shown for reference, no alert. Refresh with analyze <slug>."
            )
        )
    if r.rows:
        lines += [
            "",
            format_table(
                [
                    Column("Market", max_width=52),
                    Column("Model", "right"),
                    Column("Mkt", "right"),
                    Column("Edge", "right"),
                    Column("Net", "right"),
                    Column("Ev", "right"),
                    Column("24h Vol", "right"),
                    Column("Ends"),
                ],
                [
                    [
                        x.question,
                        fmt_pct(x.model_prob),
                        fmt_pct(x.market_prob),
                        fmt_edge(x.edge)
                        + (c.yellow(" !") if abs(x.edge) > max_edge else "")
                        + (c.yellow(" *") if x.market_odds_mentions else ""),
                        fmt_edge(x.net_edge) if x.net_edge is not None else "?",
                        x.evidence_grade + (c.yellow(" stale") if x.stale else ""),
                        fmt_compact(x.volume_24h),
                        fmt_date(x.end_date),
                    ]
                    for x in r.rows
                ],
            ),
            "",
            c.dim(
                f"Net = edge after the estimated taker fee at the market price (? = fee schedule unknown). Ev = evidence grade (A strong … D mostly prior). ! = edge above {max_edge * 100:g}pp, likely a model error. * = report cites market/bookmaker odds (may be anchored). Deep-dive: analyze <slug>"
            ),
        ]
    if r.skipped:
        shown = "; ".join(f"{s['market']} ({s['reason']})" for s in r.skipped[:3])
        lines.append(
            c.dim(
                f"Skipped {len(r.skipped)}: {shown}{'…' if len(r.skipped) > 3 else ''}"
            )
        )
    return "\n".join(lines)


def handle_scan(
    a: ParsedArgs,
    db: sqlite3.Connection,
    on_progress: Callable[[str], None] | None = None,
) -> CommandResult:
    result = run_scan(
        db,
        limit=a.limit or int(num_setting("scan.limit")),
        min_edge=(
            a.min_edge if a.min_edge is not None else num_setting("alerts.min_edge")
        ),
        min_liquidity=(
            a.min_liquidity
            if a.min_liquidity is not None
            else num_setting("scan.min_liquidity")
        ),
        closing_within_days=a.closing_within,
        category=a.category,
        cache_only=a.dry_run,
        on_progress=on_progress,
    )
    return CommandResult(result, render_scan(result))


def _ts(t: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t))


def handle_edges(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    """edges — the latest stored edge per market (free: no research, no network)."""
    rows = [
        e
        for e in latest_edges(db, a.limit or 30)
        if abs(e["edge"]) >= (a.min_edge or 0)
    ]
    human = (
        format_table(
            [
                Column("Market", max_width=54),
                Column("Model", "right"),
                Column("Mkt", "right"),
                Column("Edge", "right"),
                Column("Seen"),
            ],
            [
                [
                    e["question"] or e["slug"] or e["market_id"],
                    fmt_pct(e["model_prob"]),
                    fmt_pct(e["market_prob"]),
                    fmt_edge(e["edge"]),
                    _ts(e["timestamp"]),
                ]
                for e in rows
            ],
        )
        if rows
        else "No edges recorded yet. Run `analyze <market>` or `scan`."
    )
    return CommandResult(rows, human)
