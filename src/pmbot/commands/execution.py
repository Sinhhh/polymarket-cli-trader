"""`pmbot execution`: how orders filled against the book they were placed on."""

from __future__ import annotations

import sqlite3
import time

from ..cli.parse_args import ArgError, ParsedArgs
from ..eval.execution import ExecutionReport, execution_report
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
    if not r.groups:
        return f"{head}\nNo orders in this window."
    lines = [
        head,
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
