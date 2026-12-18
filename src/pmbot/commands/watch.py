from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from dataclasses import asdict

from ..cli.parse_args import ArgError, ParsedArgs
from ..polymarket.public import fetch_order_book, resolve_market
from ..research import latest_report
from ..utils.bot_config import num_setting
from ..utils.fmt import c, fmt_edge, fmt_pct, fmt_price
from .scan import render_scan, run_scan


def _iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def handle_watch(a: ParsedArgs, db: sqlite3.Connection, stop: threading.Event) -> None:
    """watch <market>   — live YES book every --interval seconds (default 10)
    watch --scan       — run the edge scan every --interval minutes (default scan.interval)
    With --json both stream NDJSON, one object per tick. Stops when `stop` is set (Ctrl+C).
    """
    if a.scan:
        minutes = a.interval or num_setting("scan.interval")
        while not stop.is_set():
            r = run_scan(
                db,
                limit=a.limit or int(num_setting("scan.limit")),
                min_edge=(
                    a.min_edge
                    if a.min_edge is not None
                    else num_setting("alerts.min_edge")
                ),
                min_liquidity=(
                    a.min_liquidity
                    if a.min_liquidity is not None
                    else num_setting("scan.min_liquidity")
                ),
                cache_only=a.dry_run,
                category=a.category,
            )
            if a.json:
                sys.stdout.write(
                    json.dumps({"type": "scan", "timestamp": _iso(), **asdict(r)})
                    + "\n"
                )
                sys.stdout.flush()
            else:
                print(f"\n{c.dim(time.strftime('%H:%M:%S'))}\n{render_scan(r)}")
            stop.wait(minutes * 60)
        return

    if not a.positionals:
        raise ArgError(
            "Usage: watch <market> [--interval seconds]   or   watch --scan [--interval minutes]"
        )
    m = resolve_market(a.positionals[0])
    if not m.yes.asset_id:
        raise ArgError("Market has no YES asset")
    report = latest_report(db, m.id)
    seconds = max(2.0, a.interval or 10)
    if not a.json:
        print(f"{c.bold(m.question)}  {c.dim(f'(every {seconds:g}s, Ctrl+C to stop)')}")
    last: float | None = None
    while not stop.is_set():
        try:
            book = fetch_order_book(m.yes.asset_id)
            mid = book.mid
            edge = report.probability_yes - mid if report and mid is not None else None
            if a.json:
                tick = {
                    "type": "tick",
                    "timestamp": _iso(),
                    "market": m.slug or m.id,
                    "bid": book.best_bid,
                    "ask": book.best_ask,
                    "mid": mid,
                    "spread": book.spread,
                    "model_prob": report.probability_yes if report else None,
                    "edge": edge,
                }
                sys.stdout.write(json.dumps(tick) + "\n")
                sys.stdout.flush()
            else:
                move = mid - last if last is not None and mid is not None else 0
                arrow = c.green("▲") if move > 0 else c.red("▼") if move < 0 else " "
                depth_b = sum(lv.size for lv in book.bids[:5])
                depth_a = sum(lv.size for lv in book.asks[:5])
                print(
                    f"{c.dim(time.strftime('%H:%M:%S'))}  {arrow} mid {fmt_pct(mid, 1)}  bid {fmt_price(book.best_bid)}  ask {fmt_price(book.best_ask)}  "
                    f"depth {depth_b:.0f}/{depth_a:.0f}{f'  edge {fmt_edge(edge)}' if edge is not None else ''}"
                )
            last = mid
        except (
            Exception
        ) as err:  # noqa: BLE001 — keep watching through transient errors
            print(c.red(f"watch error: {err}"), file=sys.stderr)
        stop.wait(seconds)
