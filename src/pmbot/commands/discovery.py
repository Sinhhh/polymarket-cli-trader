from __future__ import annotations

import math
import time
from dataclasses import asdict, replace
from typing import Any, Literal, cast

from ..cli.parse_args import ArgError, ParsedArgs
from ..polymarket.input import looks_like_market_ref, market_url
from ..polymarket.normalize import is_tradable, market_probability
from ..polymarket.public import (
    fetch_order_book,
    fetch_price_history,
    list_events,
    list_top_markets,
    resolve_event,
    resolve_market,
    search_events,
)
from ..polymarket.types import PmEvent, PmMarket
from ..risk.kelly import liquidity_grade
from ..utils.fmt import (
    Column,
    box_header,
    c,
    fmt_compact,
    fmt_date,
    fmt_pct,
    fmt_price,
    format_table,
    kv,
)
from .types import CommandResult


def _g(n: float | None) -> str:
    return "--" if n is None else f"{n:g}"


def _prob(m: PmMarket) -> float:
    return market_probability(m) or 0.0


def _event_row(e: PmEvent) -> list[str]:
    lead = max(
        (m for m in e.markets if is_tradable(m)),
        key=lambda m: m.volume_24h,
        default=None,
    )
    return [
        e.slug or e.id,
        e.title,
        str(len(e.markets)),
        fmt_pct(market_probability(lead)) if lead else "--",
        fmt_compact(e.volume_24h),
        fmt_compact(e.liquidity),
        e.category or (e.tags[0] if e.tags else "--"),
        fmt_date(e.end_date),
    ]


def render_events(title: str, events: list[PmEvent]) -> str:
    if not events:
        return f"{title} — no results."
    table = format_table(
        [
            Column("Event slug", max_width=None),
            Column("Title", max_width=40),
            Column("Mkts", "right"),
            Column("Lead*", "right"),
            Column("24h Vol", "right"),
            Column("Liq", "right"),
            Column("Category", max_width=14),
            Column("Ends"),
        ],
        [_event_row(e) for e in events],
    )
    return "\n".join(
        [
            f"{c.bold(title)} — {len(events)} shown",
            "",
            table,
            "",
            c.dim("* YES probability of the event's most-traded open market."),
            c.dim("Drill in: search <event-slug>   ·   Analyze: analyze <slug|url>"),
        ]
    )


def render_markets(title: str, markets: list[PmMarket]) -> str:
    if not markets:
        return f"{title} — no markets."
    table = format_table(
        [
            Column("Market slug", max_width=None),
            Column("Outcome / question", max_width=36),
            Column("YES", "right"),
            Column("Bid", "right"),
            Column("Ask", "right"),
            Column("24h Vol", "right"),
            Column("Liq", "right"),
            Column("Ends"),
        ],
        [
            [
                m.slug or m.id,
                m.group_item_title or m.question,
                fmt_pct(market_probability(m)),
                fmt_price(m.best_bid),
                fmt_price(m.best_ask),
                fmt_compact(m.volume_24h),
                fmt_compact(m.liquidity),
                fmt_date(m.end_date),
            ]
            for m in markets
        ],
    )
    return "\n".join([f"{c.bold(title)} — {len(markets)} shown", "", table])


def _event_summary(e: PmEvent, markets: Any) -> dict[str, Any]:
    d = asdict(e)
    d["markets"] = markets
    return d


def handle_search(a: ParsedArgs) -> CommandResult:
    """search [query] — events by keyword; an event slug/URL drills into its markets; no query lists top markets."""
    q = " ".join(a.positionals).strip()
    limit = a.limit or 20
    if not q:
        end_max = None
        if a.closing_within is not None:
            end_max = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ",
                time.gmtime(time.time() + a.closing_within * 86_400),
            )
        markets = list_top_markets(
            limit=limit, min_liquidity=a.min_liquidity, end_date_max=end_max
        )
        return CommandResult(
            markets, render_markets("Top markets by 24h volume", markets)
        )
    if looks_like_market_ref(q):
        ev = resolve_event(q)
        markets = sorted(ev.markets, key=_prob, reverse=True)[:limit]
        return CommandResult(
            {"event": _event_summary(ev, None), "markets": markets},
            render_markets(f'Markets in "{ev.title}"', markets),
        )
    cat = (a.category or "").lower()
    events = [
        e
        for e in search_events(q, limit=limit)
        if not cat
        or cat in (e.category or "").lower()
        or any(cat in t.lower() for t in e.tags)
    ]
    return CommandResult(
        [_event_summary(e, [m.slug or m.id for m in e.markets]) for e in events],
        render_events(f'Events matching "{q}"', events),
    )


def handle_events(a: ParsedArgs) -> CommandResult:
    """events [ref] — top events, or one event's outcome ladder."""
    ref = " ".join(a.positionals).strip()
    if not ref:
        events = list_events(limit=a.limit or 20, tag_slug=a.tag)
        title = f'Top events tagged "{a.tag}"' if a.tag else "Top events by 24h volume"
        return CommandResult(
            [_event_summary(e, len(e.markets)) for e in events],
            render_events(title, events),
        )
    ev = resolve_event(ref)
    ladder = sorted((m for m in ev.markets if not m.closed), key=_prob, reverse=True)
    total = sum(_prob(m) for m in ladder)
    warn = (
        c.yellow("  (≠100% — outcomes may not be exclusive, or the book is thin)")
        if abs(total - 1) > 0.05
        else ""
    )
    lines = [
        box_header(ev.title),
        kv("Slug", ev.slug or ev.id),
        kv("Ends", fmt_date(ev.end_date)),
        kv(
            "Volume (24h / all)",
            f"{fmt_compact(ev.volume_24h)} / {fmt_compact(ev.volume)}",
        ),
        kv("Liquidity", fmt_compact(ev.liquidity)),
        (
            kv("Sum of YES prices", f"{fmt_pct(total, 1)}{warn}")
            if len(ladder) > 1
            else ""
        ),
        "",
        render_markets("Outcome ladder", ladder[: a.limit or 40]),
    ]
    return CommandResult(
        replace(ev, markets=ladder), "\n".join(x for x in lines if x is not None)
    )


def handle_market(a: ParsedArgs) -> CommandResult:
    """market <ref> — one market's detail card."""
    ref = " ".join(a.positionals).strip()
    if not ref:
        raise ArgError("Usage: market <slug|url|condition-id>")
    m = resolve_market(ref)
    status = "closed" if m.closed else "active" if m.active else "inactive"
    status += "" if m.accepting_orders else " · not accepting orders"
    status += " · neg-risk" if m.neg_risk else ""
    status += f" · v{m.protocol_version}" if m.protocol_version else ""
    change = (
        f"{'+' if m.one_day_price_change >= 0 else ''}{m.one_day_price_change * 100:.1f}pp"
        if m.one_day_price_change is not None
        else "--"
    )
    lines = [
        box_header(m.question),
        kv("Slug", m.slug or m.id),
        kv("Event", m.event_title) if m.event_title else "",
        kv("URL", market_url(m.slug, m.event_slug) or "--"),
        kv("Status", status),
        kv("YES probability", fmt_pct(market_probability(m), 1)),
        kv(
            "YES bid / ask",
            f"{fmt_price(m.best_bid)} / {fmt_price(m.best_ask)}  (spread {fmt_price(m.spread)})",
        ),
        kv("Last trade", fmt_price(m.last_trade_price)),
        kv("24h change", change),
        kv(
            "Volume (24h / all)",
            f"{fmt_compact(m.volume_24h)} / {fmt_compact(m.volume)}",
        ),
        kv("Liquidity", f"{fmt_compact(m.liquidity)} ({liquidity_grade(m)})"),
        kv("Tick / min size", f"{_g(m.tick_size)} / {_g(m.min_order_size)} shares"),
        kv("Ends", fmt_date(m.end_date)),
        f"\n  {c.dim(m.description[:1500])}" if a.verbose and m.description else "",
    ]
    return CommandResult(m, "\n".join(x for x in lines if x))


def handle_book(a: ParsedArgs) -> CommandResult:
    """book <ref> [--side no] — order book depth for one outcome."""
    if not a.positionals:
        raise ArgError("Usage: book <market> [--side yes|no] [--limit N]")
    m = resolve_market(a.positionals[0])
    side = a.side or "yes"
    asset_id = m.yes.asset_id if side == "yes" else m.no.asset_id
    if not asset_id:
        raise ArgError(f"Market has no {side.upper()} asset")
    book = fetch_order_book(asset_id)
    rows = []
    for i in range(a.limit or 10):
        b = book.bids[i] if i < len(book.bids) else None
        k = book.asks[i] if i < len(book.asks) else None
        if not b and not k:
            break
        rows.append(
            [
                f"{b.size:.2f}" if b else "",
                c.green(fmt_price(b.price)) if b else "",
                c.red(fmt_price(k.price)) if k else "",
                f"{k.size:.2f}" if k else "",
            ]
        )
    human = "\n".join(
        [
            f"{c.bold(m.question)} — {side.upper()} book",
            f"Best bid {fmt_price(book.best_bid)} · best ask {fmt_price(book.best_ask)} · mid {fmt_price(book.mid)} · spread {fmt_price(book.spread)}",
            "",
            format_table(
                [
                    Column("Bid size", "right"),
                    Column("Bid", "right"),
                    Column("Ask", "right"),
                    Column("Ask size", "right"),
                ],
                rows,
            ),
        ]
    )
    return CommandResult(
        {"market": m.slug or m.id, "side": side, **asdict(book)}, human
    )


INTERVALS = ("1h", "6h", "1d", "1w", "1m", "max")


def handle_history(a: ParsedArgs) -> CommandResult:
    """history <ref> [interval] — YES price history sparkline."""
    if not a.positionals:
        raise ArgError("Usage: history <market> [1d|1w|1m|max]")
    interval = a.positionals[1] if len(a.positionals) > 1 else "1m"
    if interval not in INTERVALS:
        raise ArgError("Interval must be one of 1h, 6h, 1d, 1w, 1m, max")
    m = resolve_market(a.positionals[0])
    if not m.yes.asset_id:
        raise ArgError("Market has no YES asset")
    pts = fetch_price_history(
        m.yes.asset_id, cast(Literal["1h", "6h", "1d", "1w", "1m", "max"], interval)
    )
    if not pts:
        human = "No price history."
    else:
        ps = [p for _, p in pts]
        human = (
            f"{c.bold(m.question)} ({interval})\n  {sparkline(ps)}\n"
            f"  {fmt_pct(ps[0])} → {fmt_pct(ps[-1])}  (low {fmt_pct(min(ps))}, high {fmt_pct(max(ps))})"
        )
    return CommandResult(
        {
            "market": m.slug or m.id,
            "interval": interval,
            "points": [{"t": t, "p": p} for t, p in pts],
        },
        human,
    )


def sparkline(values: list[float], width: int = 60) -> str:
    if not values:
        return ""
    step = max(1, math.ceil(len(values) / width))
    sampled = values[::step]
    lo, hi = min(sampled), max(sampled)
    bars = "▁▂▃▄▅▆▇█"
    return "".join(
        bars[3 if hi == lo else round((v - lo) / (hi - lo) * 7)] for v in sampled
    )
