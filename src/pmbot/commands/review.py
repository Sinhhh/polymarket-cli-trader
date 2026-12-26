"""`pmbot review`: should each open position be held, re-researched or exited?

For a held side with model probability q, holding is worth q per share at
resolution; selling now is worth what the bids pay. So
    hold_edge = q − liquidation VWAP, net of the taker fee
compares the two. With an unknown fee schedule nothing is called an EXIT. The review only reads: it never places an order, and its
suggested command is a marketable sell whose price execute_order() works out
from a fresh book when (and if) the user runs it.

Scope: positions in pmbot's local ledger only (not the whole wallet), one
market fetch, one order book per held token and at most one research run per
market."""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from ..cli.parse_args import ParsedArgs
from ..db import now_sec
from ..db.repo import Row, get_open_positions
from ..eval.settle import resolved_yes
from ..polymarket.normalize import market_probability
from ..polymarket.public import fetch_markets_by_ids, fetch_order_book
from ..polymarket.types import PmMarket, PmOrderBook
from ..research import (
    ResearchBudgetExceededError,
    daily_room,
    exit_stale_reason,
    get_research,
    research_budget_problem,
)
from ..research.busy import BUSY
from ..research.eligibility import market_timing
from ..research.types import ResearchReport
from ..trading.liquidation import LiquidationEstimate, estimate_liquidation
from ..utils.bot_config import num_setting
from ..utils.fmt import (
    Column,
    c,
    fmt_pct,
    fmt_price,
    fmt_signed_usd,
    format_age,
    format_table,
)
from .types import CommandResult

Action = Literal[
    "UNKNOWN",
    "SETTLE",
    "WAIT RESOLUTION",
    "RESEARCH",
    "REFRESH",
    "NO EXIT LIQUIDITY",
    "EXIT",
    "REASSESS",
    "WATCH",
    "HOLD",
]
EXIT_ACTIONS = ("EXIT", "REASSESS")
SUGGESTED_SLIPPAGE = 0.02


@dataclass
class ReviewRow:
    market_id: str
    slug: str | None
    question: str | None
    side: str
    shares: float
    avg_price: float
    action: Action
    reason: str
    uncertain: bool = False  # HOLD whose edge vanishes at the low end of the range
    best_bid: float | None = None
    gross_vwap: float | None = None
    net_vwap: float | None = None  # after the taker fee; None: fee unknown
    exit_fee: float | None = None
    liquidatable_shares: float | None = None
    unliquidated_shares: float | None = None
    est_pnl: float | None = None  # on the liquidatable shares only, gross of fees
    model_prob_held: float | None = None
    prob_low_held: float | None = None
    prob_high_held: float | None = None
    hold_edge: float | None = None  # net of the exit fee; None when it is unknown
    gross_hold_edge: float | None = None
    hold_edge_low: float | None = None
    report_created_at: int | None = None
    report_stale_reason: str | None = None
    expected_end: str | None = None
    hours_to_end: float | None = None
    book_at: float | None = None  # when the book was fetched
    last_change_at: float | None = None  # its last change, by the exchange's clock
    invalidation: list[str] = field(default_factory=list)
    suggested_command: str | None = None
    suggestion_blocked: str | None = None
    position_id: int | None = None
    report_id: int | None = None
    # MarketTiming status: research is blocked unless pre-event.
    timing: str | None = None
    timing_reason: str | None = None
    asset_id: str | None = None  # token held


def _hours_to(end_date: str | None, now: float) -> float | None:
    if not end_date:
        return None
    try:
        end = datetime.fromisoformat(end_date.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    return (end - now) / 3600


def _held_view(
    report: ResearchReport, side: str
) -> tuple[float, float | None, float | None]:
    """(q, low, high) for the side held: YES as reported, NO mirrored."""
    p, lo, hi = report.probability_yes, report.probability_low, report.probability_high
    if side == "yes":
        return p, lo, hi
    return (
        1 - p,
        (1 - hi) if hi is not None else None,
        (1 - lo) if lo is not None else None,
    )


def _floor2(n: float) -> float:
    return math.floor(n * 100 + 1e-9) / 100


def suggested_sell(ref: str, shares: float, side: str, paper: bool) -> str:
    """A marketable sell with a slippage cap. The trading mode is always explicit:
    live is the CLI default, so a suggestion without a flag could trade real money."""
    mode = "--paper" if paper else "--live"
    return f"pmbot sell {ref} {_floor2(shares):g} {side} {mode} --slippage {SUGGESTED_SLIPPAGE:g}"


def review_position(
    pos: Row,
    market: PmMarket | None,
    report: ResearchReport | None,
    liq: LiquidationEstimate | None,
    *,
    paper: bool,
    now: float,
    market_error: str | None = None,
    book_error: str | None = None,
    shadow: bool = False,
) -> ReviewRow:
    """Pure decision for one position. Rules apply in order; the first match wins."""
    side = pos["side"]
    row = ReviewRow(
        market_id=pos["market_id"],
        slug=pos.get("slug") or (market.slug if market else None),
        question=pos.get("question") or (market.question if market else None),
        side=side,
        shares=pos["shares"],
        avg_price=pos["avg_price"],
        action="UNKNOWN",
        reason="",
        position_id=pos.get("id"),
        asset_id=pos.get("asset_id"),
    )

    def done(action: Action, reason: str) -> ReviewRow:
        row.action, row.reason = action, reason
        return row

    # 1–3: what state is the market in?
    if market is None:
        why = (
            f"market data unavailable ({market_error})"
            if market_error
            else "market not found"
        )
        return done("UNKNOWN", why)
    row.expected_end = market.end_date
    row.hours_to_end = _hours_to(market.end_date, now)
    timing = market_timing(market, now)
    row.timing, row.timing_reason = timing.status, timing.reason
    # Leads the reason so it survives the table's truncation.
    blocked = "" if timing.research_allowed else f"research blocked ({timing.reason})"
    outcome = resolved_yes(market)
    if outcome is not None:
        won = outcome == (side == "yes")
        return done(
            "SETTLE",
            f"resolved {'YES' if outcome else 'NO'} ({'won' if won else 'lost'}) — run `pmbot settle`",
        )
    if market.closed:
        return done("WAIT RESOLUTION", "market closed, outcome not final yet")

    # Liquidation numbers are shown whenever there is a book, whatever the action.
    if liq is not None:
        row.best_bid, row.gross_vwap = liq.best_bid, liq.gross_vwap
        row.net_vwap, row.exit_fee = liq.net_vwap, liq.exit_fee
        row.liquidatable_shares, row.unliquidated_shares = (
            liq.liquidatable_shares,
            liq.unliquidated_shares,
        )
        row.book_at, row.last_change_at = liq.book_at, liq.last_change_at
        if liq.liquidatable_shares > 0:
            row.est_pnl = liq.gross_proceeds - liq.liquidatable_shares * row.avg_price

    # 4–5: is there a trustworthy model view?
    if report is None:
        return done(
            "RESEARCH",
            (
                f"{blocked}: no research report"
                if blocked
                else "no research report — `pmbot analyze` (costs one research run)"
            ),
        )
    row.report_created_at = report.created_at
    row.report_id = report.id
    row.report_stale_reason = report.stale_reason
    row.invalidation = list(report.invalidation)
    q, lo, hi = _held_view(report, side)
    row.model_prob_held, row.prob_low_held, row.prob_high_held = q, lo, hi
    if liq is not None and liq.gross_vwap is not None:
        row.gross_hold_edge = q - liq.gross_vwap
        if liq.net_vwap is not None:
            row.hold_edge = q - liq.net_vwap
            row.hold_edge_low = (lo - liq.net_vwap) if lo is not None else None
    if report.stale_reason:
        stale = f"report is stale: {report.stale_reason}"
        return done("REFRESH", f"{blocked}; {stale}" if blocked else stale)

    # 6: can it be sold at all?
    if liq is None or row.gross_hold_edge is None:
        why = (
            f"order book unavailable ({book_error})"
            if book_error
            else "no bids for this side"
        )
        return done("NO EXIT LIQUIDITY", why)

    # With an unknown fee the gross edge is a lower bound: a fee only makes
    # selling worse. It can show that holding is right, never that selling is.
    fee_known = row.hold_edge is not None
    edge = row.hold_edge if row.hold_edge is not None else row.gross_hold_edge
    range_txt = (
        f", range {lo * 100:.0f}–{hi * 100:.0f}%"
        if lo is not None and hi is not None
        else ""
    )
    value_txt = (
        f"model {q * 100:.0f}%{range_txt} vs sell ~{fmt_price(liq.gross_vwap)}"
        + (
            f", {fmt_price(liq.net_vwap)} net of fee"
            if liq.exit_fee
            else "" if fee_known else ", exit fee unknown"
        )
    )

    # 7–8: exit, or reassess a thin edge. Not called "take profit": the position
    # may well be at a loss against its entry price.
    exit_now = fee_known and edge < -num_setting("review.exit_edge_buffer") - 1e-9
    if exit_now or edge < num_setting("review.min_hold_edge") - 1e-9:
        if exit_now:
            done("EXIT", f"selling beats holding by {-edge * 100:.1f}pp ({value_txt})")
        elif not fee_known:
            done(
                "REASSESS",
                f"the exit fee is unknown, so selling cannot be judged ({value_txt})",
            )
        else:
            done("REASSESS", f"only {edge * 100:+.1f}pp left for holding ({value_txt})")
        if shadow:
            return row  # hypothetical position: there is nothing to sell
        ref = row.slug or row.market_id
        row.suggested_command = suggested_sell(
            ref, liq.liquidatable_shares, side, paper
        )
        return row

    # 9: hold, but flag when the edge is gone at the unfavourable end of the range.
    if row.hold_edge_low is not None and row.hold_edge_low < 0:
        row.uncertain = True
    note = f"{edge * 100:+.1f}pp for holding ({value_txt})"
    if row.uncertain and row.hold_edge_low is not None:
        note += (
            f"; uncertain: {row.hold_edge_low * 100:+.1f}pp at the low end of the range"
        )

    # 10: close to the expected end.
    if row.hours_to_end is not None and 0 <= row.hours_to_end < num_setting(
        "review.ending_soon_hours"
    ):
        return done("WATCH", f"expected end in {row.hours_to_end:.0f}h; {note}")
    return done("HOLD", note)


@dataclass
class ReviewData:
    mode: Literal["paper", "live", "shadow"]
    rows: list[ReviewRow]
    notes: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)


def _needs_research(r: ResearchReport | None) -> bool:
    return r is None or r.stale_reason is not None


@dataclass
class FetchedBook:
    """A book review used, with the local time it was fetched (for recording)."""

    book: PmOrderBook | None
    fetched_at: int
    error: str | None = None


def build_review(
    db: sqlite3.Connection,
    *,
    paper: bool,
    refresh: bool = False,
    books_out: dict[str, FetchedBook] | None = None,
    shadow: bool = False,
) -> ReviewData:
    """`books_out`, when given, receives every book fetched, keyed by asset id —
    the exact inputs of the review, for `--record`. With `shadow`, reviews the open
    shadow positions (hypothetical, from passing analyze decisions) instead."""
    if shadow:
        from ..history.shadow import shadow_positions, summarize

        held = shadow_positions(db)
        positions: list[Any] = [p.as_ledger_row() for p in held if p.open]
        data = ReviewData(
            mode="shadow",
            rows=[],
            notes=[summarize(held).line()],
            limitations=[
                "Shadow positions are hypothetical: one per market, opened from each analyze decision that passed the risk gates. No order was placed and nothing here places one.",
                "They cover only markets someone analyzed, so a selection effect remains.",
                "Prices are an order-book snapshot; Net is after the taker fee, P&L is before it. A fill is not guaranteed.",
            ],
        )
    else:
        positions = get_open_positions(db, paper)
        data = ReviewData(
            mode="paper" if paper else "live",
            rows=[],
            limitations=[
                "Positions from pmbot's local ledger only, not every position in the wallet.",
                "Prices are an order-book snapshot; Net is after the taker fee, P&L is before it. A fill is not guaranteed.",
            ],
        )
    if not paper and not shadow:
        data.limitations.append(
            "Live fills since the last `pmbot sync` (resting or partially filled orders) are not in the ledger: run `pmbot sync` before selling."
        )
    if not positions:
        return data

    ids = list(dict.fromkeys(p["market_id"] for p in positions))
    fetch = fetch_markets_by_ids(ids, closed=None)
    if fetch.error:
        data.notes.append(f"Market fetch failed: {fetch.error}")

    open_markets = {i: m for i, m in fetch.markets.items() if not m.closed}

    # One research lookup per market: cache first (free), then refresh only the
    # missing or stale ones, and only with --refresh.
    reports: dict[str, ResearchReport | None] = {}
    for mid, m in open_markets.items():
        reports[mid] = get_research(
            db, m, cache_only=True, market_prob=market_probability(m)
        )
    need = [mid for mid, r in reports.items() if _needs_research(r)]
    # Pre-event gate: --refresh never researches a market whose result may be public.
    gated = {mid: market_timing(open_markets[mid]) for mid in need}
    skipped = [mid for mid in need if not gated[mid].research_allowed]
    need = [mid for mid in need if gated[mid].research_allowed]
    if refresh and skipped:
        data.notes.append(
            f"Refresh skipped {len(skipped)} market(s) whose result may already be public: "
            + ", ".join(
                f"{open_markets[mid].slug or mid} ({gated[mid].reason})"
                for mid in skipped
            )
        )
    if refresh and need:
        left, why = daily_room(db, len(need))
        provider = None  # one for all: what it learns of a busy LLM holds for the rest
        try:  # the call and search caps need the provider's worst case
            from ..research import (
                create_research_provider,
            )  # looked up now (tests patch it)

            provider = create_research_provider()
            left, why2 = research_budget_problem(db, provider, left)
            why = why2 or why
        except (
            Exception
        ):  # noqa: BLE001 — no provider: the refresh below says so per market
            pass
        data.notes.append(
            f"Refresh: {len(need)} market(s) need research, {left} can be researched today"
            + (f" ({why})." if why and left < len(need) else ".")
        )
        for mid in need:
            m = open_markets[mid]
            patience = getattr(provider, "patience", None)
            if patience is not None and patience.gave_up:
                data.notes.append(f"Refresh stopped: {BUSY}. Try again later.")
                break
            try:
                reports[mid] = get_research(
                    db, m, provider=provider, market_prob=market_probability(m)
                )
            except ResearchBudgetExceededError:
                data.notes.append(
                    f"Research budget used up before {m.slug or mid} could be researched."
                )
            except (
                Exception
            ) as err:  # noqa: BLE001 — one failed provider call should not hide the rest
                data.notes.append(f"Research failed for {m.slug or mid}: {err}")
        still = [mid for mid in need if _needs_research(reports.get(mid))]
        if still:
            data.notes.append(
                f"{len(still)} market(s) still lack a fresh report (budget or provider error)."
            )
    elif need:
        data.notes.append(
            f"{len(need)} market(s) lack a fresh report; `pmbot review --refresh` researches them (costs research runs)."
        )

    # One book per held token.
    books: dict[str, PmOrderBook | None] = {}
    book_errors: dict[str, str] = {}
    fetched_at: dict[str, int] = {}
    for p in positions:
        if p["market_id"] in open_markets and p["asset_id"] not in books:
            try:
                books[p["asset_id"]] = fetch_order_book(p["asset_id"])
                fetched_at[p["asset_id"]] = now_sec()
            except Exception as err:  # noqa: BLE001
                books[p["asset_id"]] = None
                book_errors[p["asset_id"]] = f"{type(err).__name__}: {err}"[:160]
            if books_out is not None:
                books_out[p["asset_id"]] = FetchedBook(
                    books[p["asset_id"]], now_sec(), book_errors.get(p["asset_id"])
                )

    now = now_sec()
    for p in positions:
        market = fetch.markets.get(p["market_id"])
        book = books.get(p["asset_id"])
        liq = (
            estimate_liquidation(
                book,
                p["shares"],
                fetched_at.get(p["asset_id"]),
                fee=market.fee if market is not None else None,
            )
            if book is not None
            else None
        )
        report = reports.get(p["market_id"])
        expired = False
        if market is not None and report is not None and report.stale_reason:
            # Good enough to judge a position already held, for a day (§5.1).
            why = exit_stale_reason(report, market_probability(market), now)
            expired = why is None
            report = report.model_copy(update={"stale_reason": why})
        row = review_position(
            p,
            market,
            report,
            liq,
            paper=paper,
            now=now,
            shadow=shadow,
            market_error=fetch.error if market is None else None,
            book_error=book_errors.get(p["asset_id"]),
        )
        if expired and row.report_id is not None:
            row.report_stale_reason = "expired"
            row.reason += "; report expired, still used for exits"
        data.rows.append(row)
    return data


_ACTION_COLOR: dict[str, Any] = {
    "EXIT": c.red,
    "REASSESS": c.yellow,
    "WATCH": c.yellow,
    "REFRESH": c.yellow,
    "RESEARCH": c.yellow,
    "NO EXIT LIQUIDITY": c.yellow,
    "UNKNOWN": c.red,
    "HOLD": c.green,
    "SETTLE": c.cyan,
    "WAIT RESOLUTION": c.dim,
}


def _model_cell(r: ReviewRow) -> str:
    if r.model_prob_held is None:
        return "--"
    if r.prob_low_held is None or r.prob_high_held is None:
        return fmt_pct(r.model_prob_held)
    return f"{fmt_pct(r.model_prob_held)} ({r.prob_low_held * 100:.0f}–{r.prob_high_held * 100:.0f})"


def _vwap_cell(r: ReviewRow) -> str:
    if r.gross_vwap is None:
        return "--"
    if r.unliquidated_shares:
        return (
            f"{fmt_price(r.gross_vwap)} (fills {r.liquidatable_shares:g}/{r.shares:g})"
        )
    return fmt_price(r.gross_vwap)


def render_review(d: ReviewData) -> str:
    title = c.bold(f"Position review ({d.mode}) — {len(d.rows)} open")
    if not d.rows:
        empty = (
            "No open shadow positions."
            if d.mode == "shadow"
            else "No open positions in the local ledger."
        )
        return "\n".join([title, "", empty, *(c.yellow(n) for n in d.notes)])
    table = format_table(
        [
            Column("Market", max_width=None),
            Column("Side"),
            Column("Shares", "right"),
            Column("Entry", "right"),
            Column("Best bid", "right"),
            Column("VWAP", "right"),
            Column("Net", "right"),
            Column("Est. P&L", "right"),
            Column("Model (range)", "right"),
            Column("Action"),
            Column("Why", max_width=60),
        ],
        [
            [
                r.slug or r.market_id,
                r.side.upper(),
                f"{r.shares:g}",
                fmt_price(r.avg_price),
                fmt_price(r.best_bid),
                _vwap_cell(r),
                fmt_price(r.net_vwap),
                fmt_signed_usd(r.est_pnl),
                _model_cell(r),
                _ACTION_COLOR.get(r.action, str)(
                    r.action + (" ⚠" if r.uncertain else "")
                ),
                r.reason,
            ]
            for r in d.rows
        ],
    )
    lines = [title, "", table]
    suggestions = [r for r in d.rows if r.suggested_command]
    if suggestions:
        lines += [
            "",
            c.bold("Suggested (not placed — suggestion only, fill not guaranteed):"),
        ]
        for r in suggestions:
            lines.append(f"  {r.suggested_command}")
            if r.suggestion_blocked:
                lines.append(f"    {c.red('blocked: ' + r.suggestion_blocked)}")
    theses = [
        r
        for r in d.rows
        if r.invalidation and r.action in ("HOLD", "WATCH", "REASSESS")
    ]
    if theses:
        lines += [
            "",
            c.bold(
                "Check thesis (would change the model's mind — check these yourself):"
            ),
        ]
        for r in theses:
            lines.append(f"  {r.slug or r.market_id}:")
            lines += [f"    • {x.rstrip('.')}" for x in r.invalidation[:3]]
    ages = [r for r in d.rows if r.report_created_at]
    if ages:
        lines += [
            "",
            c.dim(
                "Reports: "
                + ", ".join(
                    f"{r.slug or r.market_id} {format_age(r.report_created_at or 0)}"
                    for r in ages
                )
            ),
        ]
    lines += ["", *(c.yellow(n) for n in d.notes), *(c.dim(x) for x in d.limitations)]
    return "\n".join(lines).rstrip()


def handle_review(a: ParsedArgs, db: sqlite3.Connection, paper: bool) -> CommandResult:
    if not a.record:
        data = build_review(db, paper=paper, refresh=a.refresh, shadow=a.shadow)
        return CommandResult(data, render_review(data))
    # Shadow review: the same review, plus one REVIEW_OBSERVATION event per row.
    # Recording never trades.
    from ..history.review import record_review

    books: dict[str, FetchedBook] = {}
    data = build_review(
        db, paper=paper, refresh=a.refresh, books_out=books, shadow=a.shadow
    )
    data.notes.append(record_review(db, data, books, paper=paper))
    return CommandResult(data, render_review(data))
