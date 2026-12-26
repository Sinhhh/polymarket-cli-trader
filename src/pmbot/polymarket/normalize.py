"""Boundary between py-sdk models (Decimal, datetime, nested pydantic objects) and
the bot's plain-float domain types."""

from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from .categories import asks_crypto_price, category_of
from .types import (
    NO_FEES,
    BookLevel,
    FeeParams,
    PmEvent,
    PmMarket,
    PmOrderBook,
    PmOutcome,
)


def num(v: Any) -> float | None:
    """Parse Decimal / str / number fields; None when absent or not finite."""
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        n = float(v) if isinstance(v, int | float | Decimal) else float(str(v))
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _num0(v: Any) -> float:
    n = num(v)
    return 0.0 if n is None else n


def _get(obj: Any, *path: str) -> Any:
    """Safe nested attribute (or dict key) access: _get(m, 'state', 'end_date')."""
    cur = obj
    for p in path:
        if cur is None:
            return None
        cur = cur.get(p) if isinstance(cur, dict) else getattr(cur, p, None)
    return cur


def _iso(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime | date):
        return v.isoformat()
    return str(v)


def _str(v: Any) -> str | None:
    return None if v is None else str(v)


def _enum_str(v: Any) -> str | None:
    if v is None:
        return None
    return str(getattr(v, "value", v)).lower() or None


def round_to(n: float, dp: int) -> float:
    f = 10**dp
    return math.floor(n * f + 0.5) / f if n >= 0 else -math.floor(-n * f + 0.5) / f


def _outcome(o: Any, fallback_label: str, version: int | None) -> PmOutcome:
    """Polymarket protocol V2 markets trade a position ID; legacy (V1) markets
    trade the CTF token ID. Gamma lists position IDs on some V1 markets too, and
    those have no order book, so the market's version decides which comes first."""
    token, position = _get(o, "token_id"), _get(o, "position_id")
    asset = (token or position) if version == 1 else (position or token)
    return PmOutcome(
        label=_get(o, "label") or fallback_label,
        asset_id=_str(asset),
        price=num(_get(o, "price")),
    )


def _labels(tags: Any) -> list[str]:
    out: list[str] = []
    for t in tags if isinstance(tags, list | tuple) else ():
        label = _get(t, "label") or _get(t, "slug")
        if label:
            out.append(str(label))
    return out


def _protocol_version(v: Any) -> int | None:
    s = str(getattr(v, "value", v) or "").lower()
    return 2 if s in ("v2", "2") else 1 if s in ("v1", "1") else None


def normalize_market(m: Any, event_tags: Any = None) -> PmMarket:
    """`event_tags`: of the event a market came in, which has none of its own then."""
    events = _get(m, "events") or ()
    ev = events[0] if events else None
    raw_tags = _get(m, "tags") or event_tags
    tags = _labels(raw_tags)
    mid = str(_get(m, "id"))
    version = _protocol_version(_get(m, "version"))
    return PmMarket(
        id=mid,
        slug=_get(m, "slug"),
        condition_id=_str(_get(m, "condition_id")),
        question=_get(m, "question")
        or _get(m, "group_item_title")
        or _get(m, "slug")
        or mid,
        description=_get(m, "description"),
        category=category_of(raw_tags),
        tags=tags,
        event_id=_str(_get(ev, "id")) if ev is not None else None,
        event_slug=_get(ev, "slug"),
        event_title=_get(ev, "title"),
        group_item_title=_get(m, "group_item_title"),
        end_date=_iso(_get(m, "state", "end_date")),
        active=bool(_get(m, "state", "active")),
        closed=bool(_get(m, "state", "closed")),
        accepting_orders=bool(_get(m, "state", "accepting_orders")),
        neg_risk=bool(_get(m, "state", "neg_risk")),
        protocol_version=version,
        yes=_outcome(_get(m, "outcomes", "yes"), "Yes", version),
        no=_outcome(_get(m, "outcomes", "no"), "No", version),
        best_bid=num(_get(m, "prices", "best_bid")),
        best_ask=num(_get(m, "prices", "best_ask")),
        last_trade_price=num(_get(m, "prices", "last_trade_price")),
        spread=num(_get(m, "prices", "spread")),
        one_day_price_change=num(_get(m, "prices", "one_day_price_change")),
        volume=_num0(_get(m, "metrics", "volume_num") or _get(m, "metrics", "volume")),
        volume_24h=_num0(_get(m, "metrics", "volume_24hr")),
        liquidity=_num0(
            _get(m, "metrics", "liquidity_num") or _get(m, "metrics", "liquidity")
        ),
        tick_size=num(_get(m, "trading", "minimum_tick_size")),
        min_order_size=num(_get(m, "trading", "minimum_order_size")),
        resolution_source=_get(m, "resolution", "source"),
        closed_time=_iso(_get(m, "state", "closed_time")),
        resolution_status=_enum_str(_get(m, "resolution", "resolution_status")),
        uma_resolution_status=_enum_str(_get(m, "resolution", "uma_resolution_status")),
        event_start=_iso(_get(m, "sports", "game_start_time")),
        fee=fee_params(_get(m, "trading")),
        asks_crypto_price=asks_crypto_price(raw_tags),
    )


def fee_params(trading: Any) -> FeeParams | None:
    """The market's fee schedule from Gamma `trading`. Fees disabled → a known
    zero fee; a schedule → its parameters; anything else → None (unknown)."""
    if _get(trading, "fees_enabled") is False:
        return NO_FEES
    sched = _get(trading, "fee_schedule")
    rate = num(_get(sched, "rate"))
    if sched is None or rate is None or rate < 0:
        return None
    exponent = num(_get(sched, "exponent"))
    taker_only = _get(sched, "taker_only")
    return FeeParams(
        rate=rate,
        exponent=exponent if exponent is not None else 1.0,
        # Unknown → charge the maker too (conservative).
        taker_only=bool(taker_only) if taker_only is not None else False,
        rebate_rate=num(_get(sched, "rebate_rate")) or 0.0,
    )


def normalize_event(e: Any) -> PmEvent:
    tags = _labels(_get(e, "tags"))
    eid = str(_get(e, "id"))
    return PmEvent(
        id=eid,
        slug=_get(e, "slug"),
        title=_get(e, "title") or _get(e, "slug") or eid,
        description=_get(e, "description"),
        category=category_of(_get(e, "tags")),
        end_date=_iso(_get(e, "schedule", "end_date")),
        active=bool(_get(e, "state", "active")),
        closed=bool(_get(e, "state", "closed")),
        volume=_num0(_get(e, "metrics", "volume")),
        volume_24h=_num0(_get(e, "metrics", "volume_24hr")),
        liquidity=_num0(_get(e, "metrics", "liquidity")),
        markets=[
            normalize_market(m, _get(e, "tags")) for m in (_get(e, "markets") or ())
        ],
        tags=tags,
        neg_risk=_opt_bool(_get(e, "trading", "neg_risk")),
        neg_risk_augmented=_opt_bool(_get(e, "trading", "neg_risk_augmented")),
        cumulative_markets=_opt_bool(_get(e, "trading", "cumulative_markets")),
        neg_risk_fee_bips=num(_get(e, "trading", "neg_risk_fee_bips")),
    )


def _opt_bool(v: Any) -> bool | None:
    return None if v is None else bool(v)


def normalize_book(b: Any) -> PmOrderBook:
    """The CLOB returns bids ascending (best bid LAST) and asks descending (best
    ask LAST). Re-sort so index 0 is always the best level on both sides."""

    def parse(levels: Any) -> list[BookLevel]:
        out = []
        for lv in levels or ():
            price, size = _num0(_get(lv, "price")), _num0(_get(lv, "size"))
            if size > 0 and 0 < price < 1:
                out.append(BookLevel(price=price, size=size))
        return out

    bids = sorted(parse(_get(b, "bids")), key=lambda x: -x.price)
    asks = sorted(parse(_get(b, "asks")), key=lambda x: x.price)
    best_bid = bids[0].price if bids else None
    best_ask = asks[0].price if asks else None
    ts = _get(b, "timestamp")
    return PmOrderBook(
        asset_id=str(_get(b, "asset_id")),
        bids=bids,
        asks=asks,
        best_bid=best_bid,
        best_ask=best_ask,
        mid=(
            (best_bid + best_ask) / 2
            if best_bid is not None and best_ask is not None
            else None
        ),
        spread=(
            round_to(best_ask - best_bid, 4)
            if best_bid is not None and best_ask is not None
            else None
        ),
        timestamp=ts.timestamp() if isinstance(ts, datetime) else num(ts),
    )


def market_probability(m: PmMarket) -> float | None:
    """The probability we treat as "the market's price" for YES. Matches the
    polymarket.com display rule: midpoint, unless the spread is wider than $0.10,
    in which case the last trade is shown instead."""
    if (
        m.best_bid is not None
        and m.best_ask is not None
        and m.best_ask > 0
        and m.best_ask - m.best_bid <= 0.1 + 1e-12
    ):
        return round_to((m.best_bid + m.best_ask) / 2, 4)
    if m.last_trade_price is not None:
        return m.last_trade_price
    return m.yes.price


def is_tradable(m: PmMarket) -> bool:
    return (
        m.active
        and not m.closed
        and m.accepting_orders
        and m.yes.asset_id is not None
        and m.no.asset_id is not None
    )
