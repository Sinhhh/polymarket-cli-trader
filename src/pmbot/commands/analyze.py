from __future__ import annotations

import sqlite3
import textwrap
from dataclasses import dataclass, field
from typing import Any

from ..cli.parse_args import ArgError, ParsedArgs
from ..db import now_sec
from ..history.events import record_decision
from ..history.shadow import open_shadow, shadow_enabled
from ..history.snapshots import (
    BookFetch,
    BookFetcher,
    book_levels,
    book_records,
    fetch_books,
    market_quote,
    write_market_snapshot,
)
from ..history.store import history_enabled
from ..polymarket.fresh import fresh_market
from ..polymarket.input import market_url
from ..polymarket.normalize import is_tradable, market_probability
from ..polymarket.public import fetch_order_book, resolve_market
from ..polymarket.types import PmMarket
from ..research import cache_stale_reason, get_research, record_quote_after
from ..research.anchoring import anchoring_warning, market_odds_mentions
from ..research.edge import (
    EdgeSnapshot,
    NetEdge,
    compute_edge,
    driver_conflict,
    net_edge_at_fill,
    record_edge,
)
from ..research.eligibility import ResearchBlockedError, market_timing
from ..research.role_policy import policy_effects, policy_hash
from ..research.types import ResearchReport, method_status
from ..risk.gate import RiskGateResult, risk_gate
from ..risk.kelly import (
    KellyResult,
    liquidity_grade,
    multiplier_label,
)
from ..trading.ai_policy import adaptive_kelly
from ..trading.bankroll import Bankroll, get_bankroll
from ..utils.bot_config import num_setting
from ..utils.fmt import box_header, c, fmt_edge, fmt_pct, fmt_price, format_age, kv
from .types import CommandResult


@dataclass
class AnalyzeData:
    market: PmMarket
    url: str | None
    report: ResearchReport
    edge: EdgeSnapshot | None
    kelly: KellyResult | None
    risk_gate: RiskGateResult | None
    bankroll: Bankroll
    liquidity_grade: str
    # Market/bookmaker odds the report cites (possible anchoring), and every warning
    # shown in the text output — kept in the data so --json consumers see them too.
    market_odds_mentions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    timing: dict[str, Any] | None = None  # MarketTiming at decision time
    shadow_position_id: int | None = None  # SHADOW_OPEN event opened by this decision
    # The sized buy's executable edge, gross and net of its estimated taker fee:
    # net Kelly sized on the net edge.
    net_edge: NetEdge | None = None


def analyze_market(
    db: sqlite3.Connection,
    market: PmMarket,
    *,
    refresh: bool = False,
    paper: bool,
    source: str = "cli",
    book_fetcher: BookFetcher | None = None,
) -> AnalyzeData:
    # The market (and its Gamma quote, which sizing uses) is already in hand.
    quote_observed_by = now_sec()
    # Pre-event gate, before research and before a cached report is reused: once
    # the result may be public, neither a new forecast nor a size is meaningful.
    timing = market_timing(market, quote_observed_by)
    if not timing.research_allowed:
        raise ResearchBlockedError(market, timing)
    report = get_research(
        db, market, refresh=refresh, market_prob=market_probability(market)
    )
    if not report:
        raise RuntimeError("No research available for this market")
    reread_problem, moved = None, None
    if not report.from_cache:
        # The research took minutes: price it on the market as it is now. Without
        # a new quote there is no edge and no size (roadmap v0.11.1 §3.1).
        quote_observed_by = now_sec()
        again, why = fresh_market(market.id)
        if again is None:
            reread_problem = f"the market could not be read again ({why})"
        else:
            market, timing = again, market_timing(again)
            record_quote_after(db, report.id, market_probability(market))
            moved = cache_stale_reason(report, market_probability(market))
            if not timing.research_allowed:
                reread_problem = f"{timing.reason} ({timing.status})"
    # Order books for both outcome tokens, fetched BEFORE the decision: sizing
    # prices on them, and the snapshot records exactly what sizing saw.
    record = history_enabled()
    fetched = (
        fetch_books(market, book_fetcher or fetch_order_book)
        if is_tradable(market) and reread_problem is None
        else {}
    )
    data = build_decision(
        db,
        market,
        report,
        fetched,
        paper=paper,
        bankroll=get_bankroll(db, paper),
        timing=timing.to_dict(),
        priced=reread_problem is None,
    )
    # Record every evaluation — a cached report re-marked to today's price is a new data point.
    if data.edge:
        record_edge(db, market, data.edge, report.id)
    if reread_problem:
        data.warnings.append(
            f"No edge and no size after the research: {reread_problem}."
        )
    elif moved:
        data.warnings.append(
            f"The price changed while the research ran: {moved}. An AI order on this report is refused."
        )
    if record:
        data.warnings += _record(
            db, data, fetched, source, paper=paper, observed_by=quote_observed_by
        )
    return data


def build_decision(
    db: sqlite3.Connection,
    market: PmMarket,
    report: ResearchReport,
    fetched: dict[str, BookFetch],
    *,
    paper: bool,
    bankroll: Bankroll,
    timing: dict[str, Any],
    priced: bool = True,
    kelly: KellyResult | None = None,
) -> AnalyzeData:
    """The decision on one market: edge, size, gates and warnings on these books.
    The only builder: `analyze` and the runtime's entries both go through it, so
    their DECISION events cannot drift apart. The runtime passes the `kelly` it
    acts on. Not `priced`: no trustworthy quote, so no edge and no size."""
    edge = (
        compute_edge(market, report.probability_yes, report.evidence_grade)
        if priced
        else None
    )
    if edge and kelly is None:
        kelly = adaptive_kelly(market, report, bankroll.available, fetched)
    gate = (
        risk_gate(
            market=market,
            kelly=kelly,
            db=db,
            paper=paper,
            model_prob=report.probability_yes,
        )
        if kelly
        else None
    )
    data = AnalyzeData(
        market,
        market_url(market.slug, market.event_slug),
        report,
        edge,
        kelly,
        gate,
        bankroll,
        liquidity_grade(market),
        market_odds_mentions=market_odds_mentions(report),
        timing=timing,
        net_edge=net_edge_at_fill(kelly),
    )
    data.warnings = _warnings(data)
    if timing["status"] == "TIMING_UNKNOWN":
        data.warnings.append(
            "Timing unknown: no event start or scheduled end, so pmbot cannot tell "
            "whether the result is already public."
        )
    return data


def record_decision_event(
    db: sqlite3.Connection,
    d: AnalyzeData,
    fetched: dict[str, BookFetch],
    *,
    source: str,
    paper: bool,
    observed_by: int,
    decision_at: int,
) -> tuple[int | None, str | None, list[str]]:
    """Write the book snapshot and the DECISION event exactly as decided. Returns
    (event id, snapshot id, what could not be recorded); never raises."""
    problems: list[str] = []
    quote = market_quote(d.market, observed_by)
    books = book_records(fetched)
    snapshot_id = None
    # Book summaries always go into the decision (status, fetch time); the
    # snapshot file with the levels only when history.book_levels > 0.
    if books and book_levels() > 0:
        snapshot_id, err = write_market_snapshot(
            d.market,
            context="runtime" if source == "runtime" else "analyze",
            books=books,
            quote=quote,
        )
        if err:
            problems.append(f"History: {err}")
    decision_id, err = record_decision(
        db,
        d,
        source=source,
        paper=paper,
        quote=quote,
        books=books,
        snapshot_id=snapshot_id,
        decision_at=decision_at,
    )
    if err:
        problems.append(f"History: {err}")
    return decision_id, snapshot_id, problems


def _record(
    db: sqlite3.Connection,
    d: AnalyzeData,
    fetched: dict[str, BookFetch],
    source: str,
    *,
    paper: bool,
    observed_by: int,
) -> list[str]:
    """Record an analysis and open its shadow position, if it earns one."""
    decision_at = now_sec()
    decision_id, snapshot_id, problems = record_decision_event(
        db,
        d,
        fetched,
        source=source,
        paper=paper,
        observed_by=observed_by,
        decision_at=decision_at,
    )
    if shadow_enabled():
        d.shadow_position_id, err = open_shadow(
            db,
            d,
            decision_event_id=decision_id,
            decision_at=decision_at,
            source=source,
            paper=paper,
            snapshot_id=snapshot_id,
        )
        if err:
            problems.append(f"History: {err}")
    return problems


def _warnings(d: AnalyzeData) -> list[str]:
    out = []
    if d.edge and d.edge.low_evidence:
        out.append(
            "Evidence grade D: the estimate is mostly a prior — treat this edge as weak."
        )
    if d.report.stale_reason:
        out.append(
            f"Cached report is stale ({d.report.stale_reason}) and was not refreshed: the daily research budget is used up."
        )
    sanity = (
        next((ch for ch in d.risk_gate.checks if ch.name == "sanity"), None)
        if d.risk_gate
        else None
    )
    if sanity and not sanity.passed:
        out.append(
            f"Sanity check failed: {sanity.reason}. Do not trade on this report."
        )
    conflict = driver_conflict(d.report.probability_yes, d.report.drivers)
    if conflict:
        out.append(conflict)
    anchored = anchoring_warning(d.market_odds_mentions)
    if anchored:
        out.append(anchored)
    out += _structure_warnings(d.report)
    k = d.kelly
    if (
        k
        and k.conservative_edge is not None
        and k.executable_edge >= num_setting("risk.min_edge_threshold")
        and k.conservative_edge < num_setting("risk.min_edge_threshold")
    ):
        out.append(
            f"Edge does not hold at the unfavourable end of the range (conservative edge {k.conservative_edge * 100:+.1f}pp) — not a robust trade."
        )
    out += _fee_warnings(d)
    out += _pricing_warnings(k)
    return out


def _fee_warnings(d: AnalyzeData) -> list[str]:
    k, n = d.kelly, d.net_edge
    if k is None or n is None or n.net_edge is None or k.shares > 0:
        return []
    threshold = num_setting("risk.min_edge_threshold")
    if n.gross_edge >= threshold and n.net_edge < threshold:
        return [
            f"Fees turn a {n.gross_edge * 100:+.1f}pp edge into {n.net_edge * 100:+.1f}pp net, "
            f"below the {threshold * 100:g}pp threshold: not sized."
        ]
    return []


def _pricing_warnings(k: KellyResult | None) -> list[str]:
    if k is None or k.pricing_source != "clob":
        return []
    out = []
    gap = (
        k.best_ask - k.gamma_ask
        if k.best_ask is not None and k.gamma_ask is not None
        else None
    )
    if gap is not None and abs(gap) > num_setting("risk.max_quote_gap") + 1e-9:
        out.append(
            f"Gamma quote and CLOB book disagree: Gamma {k.side.upper()} ask {fmt_price(k.gamma_ask)}, "
            f"CLOB best ask {fmt_price(k.best_ask)} ({gap * 100:+.1f}¢). Sized on the CLOB book."
        )
    if k.mandate_capped:
        out.append(
            "Size cut to the mandate's per-order cap (`pmbot mandate`), measured at the limit price."
        )
    if k.depth_limited:
        out.append(
            "The order book holds fewer shares than the Kelly target at prices that still clear "
            "the minimum edge: the size is capped by depth."
        )
    return out


def _structure_warnings(r: ResearchReport) -> list[str]:
    """Warnings about the report's own forecasting structure (methods, range)."""
    out = list(r.normalization_notes)
    if r.probability_low is None:
        out.append(
            "No probability range in this report (made before ranges existed, or incomplete) — sized as uncertain."
        )
    ms = method_status(r)
    if not ms.complete:
        out.append(
            f"Insufficient method estimates (missing {', '.join(ms.missing)}) — cannot tell whether the methods agree."
        )
    elif (
        ms.spread is not None
        and ms.spread > num_setting("research.max_method_spread") + 1e-9
    ):
        out.append(
            f"Methods disagree ({ms.spread * 100:.0f}pp apart) — the estimate is fragile."
        )
    return out


_EFFECT_TEXT = {
    "display_only": "display only",
    "widen_range": "widens the range",
    "uncertain_multiplier": "uncertain multiplier",
    "no_ai_size": "no AI sizing",
}


_ORIGIN_TEXT = {
    "reviewer_search": "found by the reviewer's search",
    "forecaster_source": "a source the forecaster cited, not found by the reviewer",
    "not_found": "not found in any search",
}


def _effect_tag(
    effects: dict[tuple[str, str, str], str], role: str, kind: str, level: str
) -> str:
    e = effects.get((role, kind, level), "display_only")
    text = _EFFECT_TEXT.get(e, e)
    return c.dim(f"[{text}]") if e == "display_only" else c.yellow(f"[{text}]")


def _policy_note(stored: str) -> str:
    now = policy_hash()
    if stored == now:
        return f"(policy {now})"
    return f"(policy {now}; the report was made under {stored})"


def _roles_lines(r: ResearchReport) -> list[str | None]:
    """What the resolution analyst and the adversarial reviewer returned, and what
    the policy table makes of each (in 0.9.0: display only)."""
    roles = r.roles
    if r.research_mode != "roles" or roles is None:
        return []
    # The table of the running pmbot, the one Kelly and AI orders apply now
    # (the effects stored with the report are those of the table at research time).
    effects: dict[tuple[str, str, str], str] = {
        (e.role, e.kind, e.level): e.effect for e in policy_effects(roles)
    }
    out: list[str | None] = [
        "",
        f"  {c.bold('Research roles')}  {c.dim(_policy_note(roles.policy_hash))}",
    ]
    if not roles.complete:
        failed = [f"{x.role} ({x.error})" for x in roles.runs if not x.ok]
        out.append(
            f"  {c.red('Incomplete:')} {', '.join(failed)} — AI orders refuse this report"
        )
    if roles.resolution is not None:
        out.append(
            f"  {c.bold('Resolution flags')}"
            + ("" if roles.resolution.flags else c.dim("  none"))
        )
        for f in roles.resolution.flags:
            out.append(
                f"  • {f.kind.replace('_', ' ')} ({f.severity}) {_effect_tag(effects, 'resolution', f.kind, f.severity)}  {textwrap.shorten(f.detail, 160, placeholder=' …')}"
            )
    if roles.adversarial is not None:
        out.append(
            f"  {c.bold('Counter-evidence')}"
            + ("" if roles.adversarial.items else c.dim("  none"))
        )
        for i in roles.adversarial.items:
            src = ""
            if i.source_url:
                note = _ORIGIN_TEXT.get(
                    i.source_origin
                    or ("reviewer_search" if i.source_verified else "not_found"),
                    "",
                )
                src = c.dim(f"  {i.source_url} ({note})")
            out.append(
                f"  • {i.kind.replace('_', ' ')} ({i.strength}) {_effect_tag(effects, 'adversarial', i.kind, i.strength)}  {textwrap.shorten(i.detail, 160, placeholder=' …')}{src}"
            )
    return out


def _multiplier_text(k: KellyResult) -> str:
    label = multiplier_label(k.multiplier)
    if not k.multiplier_reasons:
        return c.dim(f"Multiplier: {label}")
    return f"Multiplier: {c.yellow(label)} {c.dim('(' + ', '.join(k.multiplier_reasons) + ')')}"


def _range_text(r: ResearchReport) -> str:
    if r.probability_low is None or r.probability_high is None:
        return ""
    return f" (range {r.probability_low * 100:.0f}–{r.probability_high * 100:.0f}%)"


def _report_status(r: ResearchReport) -> str:
    if r.from_cache:
        return f"cached, {format_age(r.created_at)}"
    if r.refresh_reason:
        return f"fresh {c.dim(f'(re-researched: {r.refresh_reason})')}"
    return "fresh"


def render_analyze(d: AnalyzeData) -> str:
    m, r, edge, kelly, gate = d.market, d.report, d.edge, d.kelly, d.risk_gate
    lines: list[str | None] = [
        box_header(f"Research Report — {m.question}"),
        kv("Market", m.slug or m.id),
        kv("URL", c.dim(d.url)) if d.url else None,
        kv(
            "Model probability",
            f"{fmt_pct(r.probability_yes, 1)}{_range_text(r)}  {c.dim(f'({r.provider}/{r.model}, {r.confidence} confidence, evidence {r.evidence_grade})')}",
        ),
        kv(
            "Market price",
            fmt_pct(edge.market_prob, 1) if edge else c.dim("-- (no tradeable price)"),
        ),
        kv(
            "Edge",
            (
                f"{fmt_edge(edge.edge)}  ({edge.confidence.replace('_', ' ')} · {edge.signal.replace('_', ' ')})"
                f"  {c.dim('net of fees ' + net_text(edge.net_edge))}"
                if edge
                else "--"
            ),
        ),
        *(f"  {c.yellow('⚠ ' + w)}" for w in d.warnings),
        kv(
            "Report",
            f"{_report_status(r)} · liquidity {d.liquidity_grade}",
        ),
        "",
        f"  {c.bold('Summary')}",
        *(f"  {line}" for line in textwrap.wrap(r.summary, 88)),
    ]
    if r.base_rate:
        lines += ["", f"  {c.bold('Base rate')}  {r.base_rate}"]
    if r.method_estimates:
        lines += ["", f"  {c.bold('Estimates by method')}"]
        lines += [
            f"  • {me.method.replace('_', ' '):<14}{fmt_pct(me.probability, 0):>5}  {c.dim(textwrap.shorten(me.note, 200, placeholder=' …'))}"
            for me in r.method_estimates
        ]
    if r.invalidation:
        lines += ["", f"  {c.bold('Would change my mind')}"]
        lines += [f"  • {x}" for x in r.invalidation[:3]]
    if r.drivers:
        lines += ["", f"  {c.bold('Top drivers')}"]
        lines += [
            f"  {i}. {dr.claim}  {c.dim(f'→ {dr.direction.upper()}, impact: {dr.impact}')}"
            for i, dr in enumerate(r.drivers[:6], 1)
        ]
    if r.catalysts:
        lines += ["", f"  {c.bold('Catalysts')}"]
        lines += [
            f"  • {ct.date}  {ct.event}  {c.dim(f'({ct.impact})')}"
            for ct in r.catalysts[:5]
        ]
    if r.resolution_notes:
        lines += ["", f"  {c.bold('Resolution')}  {c.dim(r.resolution_notes[:400])}"]
    if r.sources:
        lines += ["", f"  {c.bold('Sources')}"]
        lines += [f"  - {s.title} {c.dim(s.url)}" for s in r.sources[:6]]
    lines += _roles_lines(r)
    if kelly:
        lines += [
            "",
            f"  {c.bold('Kelly sizing')}  {c.dim(f'(bankroll ${d.bankroll.available:.2f} · {d.bankroll.source})')}",
        ]
        lines.append(f"  {_multiplier_text(kelly)}")
        if kelly.shares > 0:
            detail = f"(raw f*={kelly.fraction * 100:.1f}% × {kelly.multiplier:g}{' × liquidity haircut' if kelly.liquidity_adjusted else ''} = {kelly.adjusted_fraction * 100:.2f}%)"
            lines.append(
                f"  {'Blocked by risk gates (size would be)' if gate and not gate.passed else 'Recommended'}: {kelly.shares:g} {kelly.side.upper()} shares at {fmt_price(kelly.entry_price)} = ${kelly.dollars:.2f} incl. est. fee  {c.dim(detail)}"
            )
            if kelly.pricing_source == "clob":
                lines.append(
                    c.dim(
                        f"  CLOB: best ask {fmt_price(kelly.best_ask)} · VWAP {fmt_price(kelly.entry_price)} over "
                        f"{kelly.levels_used} level(s) · limit {fmt_price(kelly.limit_price)} · sized net of the taker fee"
                    )
                )
            if d.net_edge:
                lines.append(c.dim(f"  {_net_text(d.net_edge)}"))
        else:
            lines.append(f"  No trade: {kelly.skipped_reason or 'size is zero'}")
    if gate:
        lines.append(
            "  Risk gates: "
            + "  ".join(
                f"{c.green('✓') if ch.passed else c.red('✗')} {ch.name}"
                for ch in gate.checks
            )
        )
        lines += [
            f"    {c.red('✗')} {ch.name}: {ch.reason}"
            for ch in gate.checks
            if not ch.passed
        ]
    return "\n".join(line for line in lines if line is not None)


def net_text(net: float | None) -> str:
    """A net edge for display: `?` when the fee schedule is unknown."""
    return fmt_edge(net) if net is not None else "? (fee schedule unknown)"


def _net_text(n: NetEdge) -> str:
    if n.net_edge is None or n.fee_per_share is None:
        return f"Executable edge {fmt_edge(n.gross_edge)} gross, fee schedule unknown"
    fee = f"est. fee ${n.fee:.2f}, " if n.fee is not None else "est. "
    return (
        f"Executable edge {fmt_edge(n.gross_edge)} gross → {fmt_edge(n.net_edge)} net, sized on net "
        f"({fee}{n.fee_per_share * 100:.2f}¢/share as taker)"
    )


def handle_analyze(a: ParsedArgs, db: sqlite3.Connection, paper: bool) -> CommandResult:
    ref = " ".join(a.positionals).strip()
    if not ref:
        raise ArgError("Usage: analyze <slug|url|condition-id> [--refresh]")
    data = analyze_market(db, resolve_market(ref), refresh=a.refresh, paper=paper)
    return CommandResult(data, render_analyze(data))
