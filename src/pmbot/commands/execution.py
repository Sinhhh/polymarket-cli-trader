"""`pmbot execution`: how orders filled against the book they were placed on."""

from __future__ import annotations

import sqlite3
import time

from ..cli.parse_args import ArgError, ParsedArgs
from ..eval.execution import IMMEDIATE_SECONDS, ExecutionReport, execution_report
from ..utils.fmt import Column, c, fmt_signed_usd, format_table
from .types import CommandResult

DEFAULT_DAYS = 30.0


def cents(v: float | None) -> str:
    """A per-share cost in cents, signed: + is worse for pmbot."""
    if v is None:
        return "--"
    x = round(v * 100, 2)
    return f"{x + 0.0 if x else 0.0:+.2f}¢"  # no "-0.00¢"


def price4(v: float | None) -> str:
    return "--" if v is None else f"${v:.4f}"


def handle_execution(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    days = a.days if a.days is not None else DEFAULT_DAYS
    if days <= 0:
        raise ArgError("--days must be positive")
    rep = execution_report(db, paper=a.paper, days=days)
    return CommandResult(rep, render_execution(rep, a.limit or 10))


def render_execution(r: ExecutionReport, limit: int = 10) -> str:
    scope = r.mode or "paper and live, reported apart"
    head = c.bold(f"Execution quality — last {r.days:g} days ({scope})")
    if not r.groups and not r.paper_vs_live:
        return f"{head}\nNo orders in this window."
    lines = [head]
    if r.groups:
        lines += _slippage(r, limit)
    lines += _fill_checks(r)
    lines += _paper_vs_live(r)
    lines += [
        "",
        c.dim(
            "Costs per share, share-weighted, + = worse for pmbot (paid more on a buy, received less on a sell). "
            "vs mid: spread + depth; vs touch: depth beyond the best level; vs est.: the fill against the VWAP the book "
            "promised when the order was placed (≈0 for paper by construction); vs bound: room left to the limit (≤ 0). "
            "Cost vs mid = Σ shares × vs mid. Fill rate over filled, cancelled and expired orders. Fees are separate (estimated)."
        ),
    ]
    return "\n".join(lines)


def _slippage(r: ExecutionReport, limit: int) -> list[str]:
    lines = [
        "",
        format_table(
            [
                Column("Mode"),
                Column("Source"),
                Column("Orders", "right"),
                Column("Filled", "right"),
                Column("Fill rate", "right"),
                Column("vs mid", "right"),
                Column("vs touch", "right"),
                Column("vs est.", "right"),
                Column("vs bound", "right"),
                Column("Cost vs mid", "right"),
                Column("Fees", "right"),
            ],
            [
                [
                    g.mode,
                    g.source,
                    str(g.orders),
                    f"{g.filled_shares:g}",
                    "--" if g.fill_rate is None else f"{g.fill_rate * 100:.0f}%",
                    cents(g.means.get("vs_mid")),
                    cents(g.means.get("vs_touch")),
                    cents(g.means.get("vs_estimate")),
                    cents(g.means.get("vs_bound")),
                    "--" if g.cost_vs_mid is None else fmt_signed_usd(-g.cost_vs_mid),
                    f"${g.fees:.2f}"
                    + (f" +{g.fees_unknown}?" if g.fees_unknown else ""),
                ]
                for g in r.groups
            ],
        ),
    ]
    notes = []
    for g in r.groups:
        tag = f"{g.mode}/{g.source}"
        if g.no_estimate:
            notes.append(
                f"{tag}: {g.no_estimate} order(s) from before the pre-trade estimate was recorded (vs bound and fill rate only)"
            )
        if g.assumed_shares > 0:
            notes.append(
                f"{tag}: {g.assumed_shares:g} shares booked at the order's limit with no trade record, left out of every price metric"
            )
    lines += [""] + [c.yellow(f"  ⚠ {n}") for n in notes] if notes else []
    if r.orders:
        recent = r.orders[-limit:]
        lines += [
            "",
            c.bold(f"Latest {len(recent)} order(s) with fills"),
            format_table(
                [
                    Column("When"),
                    Column("Mode"),
                    Column("Action"),
                    Column("Market", max_width=36),
                    Column("Filled", "right"),
                    Column("VWAP", "right"),
                    Column("Est.", "right"),
                    Column("vs mid", "right"),
                    Column("vs est.", "right"),
                ],
                [
                    [
                        time.strftime("%Y-%m-%d %H:%M", time.gmtime(o.created_at)),
                        o.mode,
                        f"{o.action} {o.side}",
                        o.market,
                        f"{o.filled_shares:g}/{o.requested_shares:g}",
                        price4(o.fill_vwap),
                        price4(o.est_vwap),
                        cents(o.vs_mid),
                        cents(o.vs_estimate),
                    ]
                    for o in recent
                ],
            ),
        ]
    return lines


def _fill_checks(r: ExecutionReport) -> list[str]:
    f = r.fill_checks
    if f is None:
        return []
    lines = ["", c.bold("Paper fills checked on a later book")]
    share = f.still_fillable_share
    if share is None:
        lines.append(f"{f.fills} fills, none could be checked")
    else:
        lines.append(
            f"{f.fills} fills, {share * 100:.1f}% of the shares still fillable about "
            f"{f.median_seconds:g} s later, price {cents(f.price_gap)} a share"
        )
        if f.failed:
            lines.append(c.yellow(f"  ⚠ {f.failed} could not be checked, left out"))
    lines.append(
        c.dim(
            "Within the order's own bound; the price covers the shares still fillable (+ = worse). It shows how far "
            "the book moves, not the effect of pmbot's own order."
        )
    )
    return lines


def _paper_vs_live(r: ExecutionReport) -> list[str]:
    """Live orders: the paper estimate on the same book vs the real execution."""
    if not r.paper_vs_live:
        return []
    lines = [
        "",
        c.bold("Paper vs live")
        + c.dim(
            " — live orders: the paper estimate on the same book vs the real fills"
        ),
        format_table(
            [
                Column("Source"),
                Column("Orders", "right"),
                Column("Est. shares", "right"),
                Column("Immediate", "right"),
                Column("Ratio", "right"),
                Column("As est. / less / more", "right"),
                Column("Price gap", "right"),
                Column("Fee gap", "right"),
                Column("Later (sync)", "right"),
            ],
            [
                [
                    g.source,
                    str(g.orders),
                    f"{g.est_shares:g}",
                    f"{g.imm_shares:g}",
                    (
                        "--"
                        if g.immediate_ratio is None
                        else f"{g.immediate_ratio * 100:.0f}%"
                    ),
                    f"{g.as_estimated} / {g.less} / {g.more}",
                    cents(g.price_gap),
                    cents(g.fee_gap),
                    f"{g.later_shares:g}",
                ]
                for g in r.paper_vs_live
            ],
        ),
    ]
    notes = []
    for g in r.paper_vs_live:
        if g.unresolved:
            notes.append(
                f"{g.source}: {g.unresolved} live order(s) with an unknown outcome, not compared — run `pmbot sync`"
            )
        if g.no_estimate:
            notes.append(
                f"{g.source}: {g.no_estimate} live order(s) from before the estimate was recorded, not compared"
            )
    lines += [c.yellow(f"  ⚠ {n}") for n in notes]
    lines.append(
        c.dim(
            f"Immediate = fills booked within {IMMEDIATE_SECONDS}s of the order (the post response and the read-back); "
            "a paper order gets exactly the estimate and never rests. Price gap: immediate VWAP vs the estimated VWAP "
            "(+ = worse). Fee gap: fee per share booked vs estimated, both estimates until the exchange reports fees. "
            "Later: shares `sync` booked afterwards (its time is the booking time). No paper trade is created."
        )
    )
    return lines
