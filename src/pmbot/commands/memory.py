"""`pmbot memory [market] [--category X] [--as-of T]`: what pmbot's own resolved
forecasts say, known at a point in time. Read-only: feeds no prompt, size or gate."""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime

from ..cli.parse_args import ArgError, ParsedArgs
from ..memory.recall import Recall, recall
from ..polymarket.public import resolve_market
from ..utils.fmt import Column, c, format_table
from .types import CommandResult

DEFAULT_LIMIT = 10


def handle_memory(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    as_of = a.as_of if a.as_of is not None else int(time.time())
    if as_of > time.time() + 60:
        raise ArgError("--as-of is in the future")
    category, exclude = a.category, None
    ref = " ".join(a.positionals) or None
    if ref:
        m = resolve_market(ref)
        exclude = m.id  # its own forecasts are not memories for itself
        category = category or m.category
        if not category:
            raise ArgError("This market has no category: pass --category")
    r = recall(
        db,
        as_of=as_of,
        category=category,
        exclude_market=exclude,
        limit=a.limit or DEFAULT_LIMIT,
    )
    return CommandResult(r, render_memory(r))


def _t(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M")


def _pp(v: float | None) -> str:
    return "--" if v is None else f"{v * 100:+.1f}pp"


def _n(v: float | None, fmt: str = ".3f") -> str:
    return "--" if v is None else format(v, fmt)


def render_memory(r: Recall) -> str:
    scope = f"category {r.category}" if r.category else "all categories"
    head = c.bold(f"Forecast memory — {scope}, as of {_t(r.as_of)} UTC")
    lines = [head]
    lines += [c.yellow(f"⚠ {w}") for w in r.warnings]
    s = r.stats
    if not s.n:
        lines.append("No resolved forecast was known at this time.")
        return "\n".join(lines)
    bias_dir = (
        ""
        if s.bias is None or abs(s.bias) < 0.005
        else (" (too high on YES)" if s.bias > 0 else " (too low on YES)")
    )
    lines += [
        "",
        f"Resolved forecasts known: {s.n} (one per market)"
        + (f", excluding {r.excluded_market}" if r.excluded_market else ""),
        f"Brier {_n(s.brier)} · market at the time {_n(s.market_brier)} on {s.n_market} · skill {_n(s.skill, '+.3f')}",
        f"Bias (forecast − outcome) {_pp(s.bias)}{bias_dir} · recency-weighted {_pp(s.weighted_bias)} "
        f"(half-life {r.half_life_days:g} days)",
        f"Mean forecast {_n(s.mean_forecast, '.2f')} vs observed YES rate {_n(s.observed_rate, '.2f')}",
    ]
    if r.examples:
        lines += [
            "",
            format_table(
                [
                    Column("Market", max_width=None),
                    Column("Forecast at (UTC)"),
                    Column("Model", "right"),
                    Column("Market", "right"),
                    Column("Outcome"),
                    Column("Error", "right"),
                    Column("Weight", "right"),
                ],
                [
                    [
                        e.slug or e.market_id,
                        _t(e.created_at),
                        f"{e.p:.2f}",
                        "--" if e.market_prob_at is None else f"{e.market_prob_at:.2f}",
                        "YES" if e.outcome else "NO",
                        _pp(e.error),
                        f"{e.weight:.2f}",
                    ]
                    for e in r.examples
                ],
            ),
        ]
    lines += [
        "",
        c.dim(
            "Point in time: a forecast counts only if it was made AND pmbot had observed its outcome by the as-of "
            "time; nothing later is used, not even counted. Only forecasts made before the close and the event "
            "start, the last one per market. Skill > 0 = better than the market price at the time. "
            "Read-only: this memory does not change research, sizing or any gate."
        ),
    ]
    return "\n".join(lines)
