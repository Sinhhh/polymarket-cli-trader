"""`pmbot arb-report [--days N]`: how long recorded basket candidates lasted."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from ..arb.persistence import PersistenceReport, persistence_report
from ..cli.parse_args import ArgError, ParsedArgs
from ..utils.fmt import Column, c, format_table
from .types import CommandResult

DEFAULT_DAYS = 7.0
SHOWN = 20


def handle_arb_report(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    days = a.days if a.days is not None else DEFAULT_DAYS
    if days <= 0:
        raise ArgError("--days must be positive")
    rep = persistence_report(db, days=days)
    return CommandResult(rep, render_arb_report(rep, a.limit or SHOWN))


def dur(s: float | None) -> str:
    if s is None:
        return "--"
    if s < 120:
        return f"{s:.0f}s"
    if s < 5400:
        return f"{s / 60:.0f}m"
    if s < 172800:
        return f"{s / 3600:.1f}h"
    return f"{s / 86400:.1f}d"


def _at(t: float | None) -> str:
    return (
        "--" if t is None else datetime.fromtimestamp(t, UTC).strftime("%m-%d %H:%M:%S")
    )


def render_arb_report(r: PersistenceReport, shown: int = SHOWN) -> str:
    head = c.bold(f"Basket persistence — last {r.days:g} days, {r.scans} arb-scans")
    lines = [head]
    lines += [c.yellow(f"⚠ {w}") for w in r.warnings]
    if not r.scans:
        return "\n".join(lines)
    lines += [
        "",
        f"Scans {_at(r.first_scan)} → {_at(r.last_scan)} UTC, every {dur(r.median_interval)} (median): "
        "nothing shorter can be measured.",
        f"Verified events observed: {r.events_observed} · basket observations: {r.observations} · "
        f"episodes with a positive net edge: {len(r.episodes)}",
    ]
    if r.episodes:
        lines.append(
            f"Seen in one scan only: {r.seen_once}/{len(r.episodes)} · "
            f"median lasted at least: {dur(r.median_lasted)}"
        )
        recent = sorted(r.episodes, key=lambda e: e.first_seen, reverse=True)[:shown]
        lines += [
            "",
            format_table(
                [
                    Column("Event", max_width=None),
                    Column("Basket"),
                    Column("First seen (UTC)"),
                    Column("Scans", "right"),
                    Column("Lasted ≥", "right"),
                    Column("Gone within", "right"),
                    Column("End"),
                    Column("Max profit", "right"),
                    Column("Max size", "right"),
                ],
                [
                    [
                        e.slug or e.event_id,
                        "YES on all" if e.basket == "yes_all" else "NO on all",
                        _at(e.first_seen),
                        str(e.observations),
                        dur(e.lasted_at_least),
                        dur(e.gone_within),
                        e.end,
                        f"{e.max_profit:+,.2f}",
                        f"{e.max_size:g}",
                    ]
                    for e in recent
                ],
            ),
        ]
    lines += [
        "",
        c.dim(
            "An episode = consecutive scans of one verified event where a basket had a positive net profit on the "
            "books. Lasted ≥ = last − first positive scan (0 when seen once: it lived somewhere between 0 and the next "
            "scan). Gone within = time to the next scan without it. End: gone (seen without edge), open (still in the "
            "latest scan), unobserved (the event left the scan or stopped being verified). Profit is what the books "
            "showed, never a fill: nothing was traded."
        ),
    ]
    return "\n".join(lines)
