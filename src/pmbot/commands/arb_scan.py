"""`pmbot arb-scan [event]`: structural basket prices across an event's outcomes."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from collections import Counter
from typing import Any

from ..arb.baskets import BasketQuote
from ..arb.scanner import ArbRow, ArbScanReport, run_arb_scan
from ..cli.json_out import to_jsonable
from ..cli.parse_args import ArgError, ParsedArgs
from ..history.store import history_enabled
from ..utils.fmt import Column, c, format_table
from .types import CommandResult

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


MIN_INTERVAL = 30.0  # seconds: one scan makes dozens of API calls


def handle_arb_scan(
    a: ParsedArgs, db: sqlite3.Connection, stop: threading.Event | None = None
) -> CommandResult | None:
    """One scan, or with --interval S a scan every S seconds until Ctrl+C (each one
    recorded as ARB_SCAN, for `pmbot arb-report`). Streams NDJSON with --json."""
    limit = a.limit if a.limit is not None else DEFAULT_LIMIT
    if not 1 <= limit <= MAX_LIMIT:
        raise ArgError(f"--limit must be between 1 and {MAX_LIMIT}")
    ref = " ".join(a.positionals) or None
    if a.interval is None:
        rep = run_arb_scan(db, limit=limit, event_ref=ref)
        return CommandResult(rep, render_arb_scan(rep))
    if a.interval < MIN_INTERVAL:
        raise ArgError(f"--interval must be at least {MIN_INTERVAL:g} seconds")
    if not history_enabled():
        raise ArgError(
            "--interval records every scan for `arb-report`, but history.enabled is off"
        )
    stop = stop or threading.Event()
    while not stop.is_set():
        try:
            rep = run_arb_scan(db, limit=limit, event_ref=ref)
        except Exception as e:  # noqa: BLE001 — one failed scan must not end the run
            _emit(
                a,
                {"type": "arb_scan_error", "error": f"{type(e).__name__}: {e}"},
                c.yellow(f"⚠ scan failed: {type(e).__name__}: {e}"),
            )
        else:
            _emit(
                a,
                {"type": "arb_scan", **to_jsonable(rep)},
                f"\n{c.dim(time.strftime('%H:%M:%S'))}\n{render_arb_scan(rep)}",
            )
        stop.wait(a.interval)
    return None


def _emit(a: ParsedArgs, obj: dict[str, Any], human: str) -> None:
    if a.json:
        sys.stdout.write(json.dumps(obj) + "\n")
    else:
        print(human)
    sys.stdout.flush()


def _usd(v: float | None, signed: bool = False) -> str:
    if v is None:
        return "--"
    return f"{v:+,.2f}" if signed else f"{v:,.2f}"


def _pp(v: float | None) -> str:
    return "--" if v is None else f"{v * 100:+.2f}¢"


def _basket(q: BasketQuote | None) -> str:
    if q is None:
        return "--"
    if q.profit is None:
        net = f" / {_pp(q.touch_net_edge)} net" if q.touch_net_edge is not None else ""
        return f"touch {_pp(q.touch_gross_edge)} gross{net} · {q.note or 'not sized'}"
    return (
        f"touch {_pp(q.touch_net_edge)} net · {q.size:g} × → {_usd(q.profit, True)}"
        + (" (depth)" if q.depth_limited else "")
    )


def _structural(rows: list[ArbRow]) -> str:
    return format_table(
        [
            Column("Event", max_width=None),
            Column("Outcomes", "right"),
            Column("YES on all (pays 1)"),
            Column("NO on all (pays n−1)"),
            Column("Days", "right"),
            Column("%/yr", "right"),
            Column("Leg risk", "right"),
            Column("Rec."),
        ],
        [
            [
                r.slug or r.event_id,
                str(r.outcomes),
                _basket(r.yes_all),
                _basket(r.no_all),
                "--" if r.days_to_end is None else f"{r.days_to_end:.0f}",
                "--" if r.yearly_return is None else f"{r.yearly_return * 100:.1f}%",
                _usd(_leg_risk(r), True),
                (
                    c.green(r.recommendation)
                    if r.recommendation == "monitor"
                    else r.recommendation
                ),
            ]
            for r in rows
        ],
    )


def _best(r: ArbRow) -> BasketQuote | None:
    return (
        r.yes_all if r.best == "yes_all" else r.no_all if r.best == "no_all" else None
    )


def _leg_risk(r: ArbRow) -> float | None:
    q = _best(r)
    return q.leg_risk_pnl if q is not None else None


def render_arb_scan(r: ArbScanReport) -> str:
    head = c.bold(
        f"Arb scan — {r.events_checked} events, {r.neg_risk_events} neg-risk, "
        f"{r.structural} structurally verified, {r.monitor} to monitor ({r.scanned_at})"
    )
    lines = [head]
    lines += [c.yellow(f"⚠ {w}") for w in r.warnings]
    structural = [x for x in r.rows if x.verification == "structural"]
    if structural:
        lines += ["", _structural(structural)]
        why = [x for x in structural if x.recommendation != "monitor"]
        if why:
            lines += ["", c.bold("Rejected verified events")]
            lines += [f"  {x.slug or x.event_id}: {x.why}" for x in why]
    unverified = [x for x in r.rows if x.verification != "structural"]
    if unverified:
        reasons = Counter(x.reasons[0].split(":")[0] for x in unverified)
        lines += ["", c.bold(f"Not verified ({len(unverified)} events, not priced)")]
        lines += [f"  {n} × {reason}" for reason, n in reasons.most_common()]
    lines += [
        "",
        c.dim(
            "Research only: arb-scan never places an order. A basket buys the same number of shares of every "
            "outcome as a taker and holds them to resolution; it is sized while the summed marginal ask plus taker "
            "fee stays below the payoff, then priced on the real books (VWAP + fee per match). Touch = best asks only. "
            "Leg risk = worst P&L if one leg does not fill. %/yr is simple, to the latest end date. Snapshot prices: "
            "faster traders take most gaps within seconds, so a positive edge here is a candidate to watch, not a fill. "
            "Resolution risks (50-50, disputes, different end dates) are listed in --json."
        ),
    ]
    return "\n".join(lines)
