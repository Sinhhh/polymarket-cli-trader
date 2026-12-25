"""Decision policy for AI-originated orders (sources `agent` and `analyze`).

execute_order() calls check_ai_order() itself, so no caller can skip it. An AI
BUY must be backed by a research report that is still valid, be re-sized with
net adaptive Kelly (fees subtracted level by level, with the Gamma fee schedule
checked against the exchange's CLOB schedule first) on FRESH order books and
the current bankroll, pass all six
risk-gate checks, and stay within that Kelly size: the Kelly share count is a
hard cap for AI orders, per position: shares already held on that side of
the market count against it (manual CLI orders keep a user-chosen size, bounded by
the mandate and the exposure cap). An order above the cap is refused, never
silently shrunk.

AI SELLs reduce exposure; they are held to the universal limits only."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field, replace
from typing import Any

from ..db import now_sec
from ..db.repo import find_open_position
from ..history.snapshots import BookFetch, BookFetcher, fetch_books
from ..polymarket.clob_fees import check_fee_schedule
from ..polymarket.normalize import market_probability
from ..polymarket.public import fetch_order_book
from ..polymarket.types import PmMarket, Side
from ..research import cache_stale_reason, latest_report
from ..research.anchoring import market_odds_mentions
from ..research.eligibility import market_timing
from ..research.role_policy import sizing_effects
from ..research.types import ResearchReport
from ..risk.gate import RiskGateResult, risk_gate
from ..risk.kelly import KellyResult, kelly_for_market, kelly_multiplier_for
from ..utils.bot_config import num_setting
from .bankroll import get_bankroll
from .fees import fee_per_share

AI_SOURCES = frozenset({"agent", "analyze", "runtime"})


def size_on_fetched_books(
    market: PmMarket,
    model_prob: float,
    bankroll: float,
    fetched: dict[str, BookFetch],
    **kw: Any,
) -> KellyResult:
    """Size on the CLOB books. Without both books, or with a stale one, the Gamma
    quote is priced for information only and the size is zero: a CLOB-looking
    recommendation is never built on the Gamma quote."""
    problems = []
    if not fetched:
        problems.append("the market is not accepting orders")
    max_age = num_setting("risk.max_book_age_seconds")
    for side in ("yes", "no"):
        f = fetched.get(side)
        if f is None:
            continue
        if f.book is None:
            problems.append(f"{side.upper()} book unavailable ({f.error or 'no data'})")
        elif now_sec() - f.fetched_at > max_age:
            problems.append(
                f"{side.upper()} book is {now_sec() - f.fetched_at}s old (max {max_age:g}s)"
            )
    if problems:
        info = kelly_for_market(market, model_prob, bankroll, **kw)
        return replace(
            info,
            shares=0.0,
            dollars=0.0,
            skipped_reason="No CLOB sizing: "
            + "; ".join(problems)
            + ". Gamma-quote figures are informational only.",
        )
    books = {side: f.book for side, f in fetched.items() if f.book is not None}
    return kelly_for_market(market, model_prob, bankroll, books=books, **kw)


def adaptive_kelly(
    market: PmMarket,
    report: ResearchReport,
    bankroll: float,
    fetched: dict[str, BookFetch],
) -> KellyResult:
    """The analyze sizing: adaptive multiplier from the report, plausible range for the warning edge."""
    multiplier, reasons = kelly_multiplier_for(report, market_odds_mentions(report))
    prob_range = (
        (report.probability_low, report.probability_high)
        if report.probability_low is not None and report.probability_high is not None
        else None
    )
    return size_on_fetched_books(
        market,
        report.probability_yes,
        bankroll,
        fetched,
        multiplier=multiplier,
        multiplier_reasons=reasons,
        prob_range=prob_range,
    )


@dataclass
class AiDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    report_id: int | None = None
    model_prob: float | None = None
    kelly: KellyResult | None = None
    gate: RiskGateResult | None = None
    # Refused because something could not be read, or only because the order is
    # larger than Kelly gives now: neither says anything about the report.
    read_failed: bool = False
    over_cap: bool = False

    def summary(self) -> dict[str, Any]:
        k = self.kelly
        return {
            "allowed": self.allowed,
            "reasons": self.reasons,
            "report_id": self.report_id,
            "model_prob": self.model_prob,
            "kelly_side": k.side if k else None,
            "kelly_shares": k.shares if k else None,
            "kelly_limit": k.limit_price if k else None,
            "gate": (
                [{"name": c.name, "passed": c.passed} for c in self.gate.checks]
                if self.gate
                else None
            ),
        }


def check_ai_order(
    db: sqlite3.Connection,
    *,
    market: PmMarket,
    side: Side,
    action: str,
    shares: float,
    bound: float,
    paper: bool,
    book_fetcher: BookFetcher | None = None,
) -> AiDecision:
    """`bound` is the order's worst-case price per share (limit, or touch + slippage)."""
    if action != "buy":
        return AiDecision(True, ["AI sell: reduces exposure, universal limits apply"])
    report = latest_report(db, market.id)
    if report is None:
        return AiDecision(
            False, ["No research report for this market: run analyze first"]
        )
    d = AiDecision(False, report_id=report.id, model_prob=report.probability_yes)
    timing = market_timing(market)
    if not timing.research_allowed:
        d.reasons.append(
            f"The result may already be public ({timing.status}: {timing.reason})"
        )
    stale = cache_stale_reason(report, market_probability(market))
    if stale:
        d.reasons.append(f"Research report is no longer valid ({stale})")
    if report.evidence_grade == "D":
        d.reasons.append("Research evidence grade D: the estimate is mostly a prior")
    if report.research_mode == "roles":
        # Fail closed: a roles report missing a role is not sized by the AI.
        if report.roles is None or not report.roles.complete:
            failed = [
                r.role for r in (report.roles.runs if report.roles else []) if not r.ok
            ]
            d.reasons.append(
                "Research roles report is incomplete"
                + (f" ({', '.join(failed)} failed)" if failed else "")
                + ": refresh it with `pmbot analyze --refresh`"
            )
        blocked = sizing_effects(report).no_ai_size
        if blocked:
            d.reasons.append(f"Role policy refuses AI sizing: {', '.join(blocked)}")
    if d.reasons:
        return d
    # Net Kelly subtracts the Gamma fee schedule: it must be the exchange's own
    # (CLOB) schedule, or nothing is sized. No fallback to the gross edge.
    fees = check_fee_schedule(market)
    if not fees.verified:
        d.read_failed = fees.status == "clob_unavailable"
        d.reasons.append(
            f"Fee schedule not verified: {fees.detail}. Net Kelly cannot size this buy"
        )
        return d

    fetched = fetch_books(market, book_fetcher or fetch_order_book)
    d.read_failed = any(f.book is None for f in fetched.values())
    # Gamma can lag the book, so either price is enough to outdate the report.
    yes = fetched.get("yes")
    moved = cache_stale_reason(report, yes.book.mid if yes and yes.book else None)
    if moved:
        d.reasons.append(
            f"Research report is no longer valid on the CLOB YES mid price ({moved})"
        )
    bankroll = get_bankroll(db, paper)
    kelly = adaptive_kelly(market, report, bankroll.available, fetched)
    d.kelly = kelly
    d.gate = risk_gate(
        market=market,
        kelly=kelly,
        db=db,
        paper=paper,
        model_prob=report.probability_yes,
    )
    for c in d.gate.checks:
        if not c.passed:
            d.reasons.append(f"Risk gate '{c.name}' failed: {c.reason}")
    if kelly.shares > 0 and kelly.side != side:
        d.reasons.append(
            f"Kelly recommends {kelly.side.upper()}, not {side.upper()}, at current prices"
        )
    else:
        # The cap is per POSITION, not per order: shares already held on this side
        # of this market count against it, so repeated buys cannot stack past it.
        pos = find_open_position(db, market.id, side, paper)
        held = float(pos["shares"]) if pos else 0.0
        room = max(0.0, kelly.shares - held)
        if shares > room + 1e-9:
            d.over_cap = kelly.shares > 0 and not d.reasons
            d.reasons.append(
                f"{shares:g} shares exceed the fresh adaptive-Kelly cap of {kelly.shares:g}"
                + (f" less the {held:g} already held" if held else "")
            )
    side_prob = report.probability_yes if side == "yes" else 1 - report.probability_yes
    min_edge = num_setting("risk.min_edge_threshold")
    # The worst case pays the bound plus the taker fee at the bound.
    assert market.fee is not None  # verified above
    worst_edge = side_prob - bound - fee_per_share(market.fee, bound)
    if worst_edge < min_edge - 1e-9:
        d.over_cap = False
        d.reasons.append(
            f"Worst-case price ${bound:.3f} leaves {worst_edge * 100:.1f}pp edge net of fees "
            f"(min {min_edge * 100:.0f}pp)"
        )
    d.allowed = not d.reasons
    return d
