"""Read-only market data through the official Python SDK (polymarket-client).
No wallet or credentials are needed for anything in this file."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from polymarket import PublicClient
from polymarket.errors import RequestRejectedError, TransportError, UserInputError

from .input import parse_market_ref
from .normalize import (
    is_tradable,
    normalize_book,
    normalize_event,
    normalize_market,
    num,
)
from .types import PmEvent, PmMarket, PmOrderBook, PmPosition

T = TypeVar("T")

_client: Any = None


def public_client() -> Any:
    global _client
    if _client is None:
        _client = PublicClient()
    return _client


def set_public_client_for_tests(stub: Any) -> None:
    """Test hook: inject a stub client (or None to reset)."""
    global _client
    _client = stub


class MarketNotFoundError(Exception):
    def __init__(self, user_input: str, message: str | None = None) -> None:
        super().__init__(
            message
            or f'No Polymarket market found for "{user_input}". Try `search <keywords>` to find a slug or URL.'
        )


class MarketLookupError(Exception):
    """Polymarket could not be asked, so whether the market exists is unknown."""

    def __init__(self, user_input: str, cause: BaseException) -> None:
        detail = str(cause).strip() or type(cause).__name__
        super().__init__(
            f'Could not look up "{user_input}": Polymarket did not answer ({detail}). '
            "This is not a missing market: try again in a moment."
        )


MIN_PREFIX = 8  # shorter prefixes match too much to be useful


def _is_not_found(err: BaseException) -> bool:
    """A definite "no such market" answer, as opposed to a failure to get one.
    The SDK rejects unknown slugs and ids with a 4xx; 429 and 5xx are transient."""
    if isinstance(err, UserInputError):
        return True
    if isinstance(err, RequestRejectedError):
        return err.status < 500 and err.status != 429
    return False


class _Lookup:
    """Tries lookups, retrying transient failures once, and remembers the
    transient failures so a final "not found" can say Polymarket did not answer."""

    def __init__(self) -> None:
        self.failures: list[BaseException] = []

    def __call__(self, fn: Callable[[], T]) -> T | None:
        for _ in range(2):
            try:
                return fn()
            except Exception as err:  # noqa: BLE001 — classified below
                if _is_not_found(err):
                    return None
                last = err
        self.failures.append(last)
        return None

    def not_found(self, user_input: str) -> Exception:
        if self.failures:
            return MarketLookupError(user_input, self.failures[-1])
        return MarketNotFoundError(user_input)


def _prefix_candidates(
    prefix: str, attempt: _Lookup | None = None
) -> tuple[list[str], list[PmEvent]]:
    """Events whose slug, or one of whose market slugs, starts with `prefix`.
    Returns (matching market slugs, matching events). Uses the search endpoint, so it
    finds open events only — which is what a truncated slug from our own tables is."""
    words = [w for w in prefix.split("-") if w]
    q = " ".join(
        words[:-1] if len(words) > 2 else words
    )  # the last word may itself be cut off
    found = (attempt or _attempt)(lambda: search_events(q, limit=50)) or []
    events = [e for e in found if (e.slug or "").startswith(prefix)]
    market_slugs = [
        m.slug for e in found for m in e.markets if m.slug and m.slug.startswith(prefix)
    ]
    return market_slugs, events


def _ambiguous(user_input: str, names: list[str]) -> MarketNotFoundError:
    shown = ", ".join(names[:5]) + ("…" if len(names) > 5 else "")
    return MarketNotFoundError(
        user_input,
        f'"{user_input}" matches several slugs: {shown}. Type more of the slug.',
    )


def _attempt(fn: Callable[[], T]) -> T | None:
    try:
        return fn()
    except (
        Exception
    ):  # noqa: BLE001 — "not found" and transport errors both mean "try the next shape"
        return None


def pick_primary_market(markets: list[PmMarket]) -> PmMarket | None:
    """Pick the market an event-level reference most plausibly means: the most liquid tradable one."""
    open_ = [m for m in markets if is_tradable(m)]
    pool = open_ or markets
    return max(pool, key=lambda m: m.liquidity + m.volume_24h, default=None)


def _event_pick(ev: Any) -> PmMarket | None:
    return pick_primary_market(normalize_event(ev).markets) if ev is not None else None


def resolve_market(user_input: str) -> PmMarket:
    """Resolve user input (URL, slug, condition ID, market ID, or event slug) to a market.
    Event references resolve to the event's most liquid open market."""
    pc = public_client()
    ref = parse_market_ref(user_input)
    attempt = _Lookup()

    if ref.kind == "url":
        if ref.market_slug:
            m = attempt(lambda: pc.get_market(slug=ref.market_slug, include_tag=True))
            if m is not None:
                return normalize_market(m)
        pick = _event_pick(attempt(lambda: pc.get_event(url=ref.url)))
        if pick:
            return pick
        m = attempt(lambda: pc.get_market(url=ref.url, include_tag=True))
        if m is not None:
            return normalize_market(m)
        raise attempt.not_found(user_input)

    if ref.kind == "id":
        m = attempt(lambda: pc.get_market(id=ref.value, include_tag=True))
        if m is not None:
            return normalize_market(m)
        pick = _event_pick(attempt(lambda: pc.get_event(id=ref.value)))
        if pick:
            return pick
        raise attempt.not_found(user_input)

    if ref.kind == "conditionId":
        page = attempt(
            lambda: pc.list_markets(
                condition_ids=[ref.value], page_size=1, include_tag=True
            ).first_page()
        )
        if page is not None and page.items:
            return normalize_market(page.items[0])
        raise attempt.not_found(user_input)

    m = attempt(lambda: pc.get_market(slug=ref.value, include_tag=True))
    if m is not None:
        return normalize_market(m)
    pick = _event_pick(attempt(lambda: pc.get_event(slug=ref.value)))
    if pick:
        return pick
    if ref.value and len(ref.value) >= MIN_PREFIX:
        market_slugs, events = _prefix_candidates(ref.value, attempt)
        if len(market_slugs) == 1:
            return resolve_market(market_slugs[0])
        if not market_slugs and len(events) == 1:
            ev_pick = pick_primary_market(events[0].markets)
            if ev_pick:
                return ev_pick
        if len(market_slugs) + len(events) > 1:
            raise _ambiguous(
                user_input, market_slugs + [e.slug or e.id for e in events]
            )
    raise attempt.not_found(user_input)


def resolve_event(user_input: str) -> PmEvent:
    """Resolve input to a whole event (for `events <slug>` and `search <event>`)."""
    pc = public_client()
    ref = parse_market_ref(user_input)
    attempt = _Lookup()
    ev: Any = None
    if ref.kind == "url":
        ev = attempt(lambda: pc.get_event(url=ref.url))
    elif ref.kind == "id":
        ev = attempt(lambda: pc.get_event(id=ref.value))
    elif ref.kind == "slug":
        ev = attempt(lambda: pc.get_event(slug=ref.value))
    if ev is not None:
        return normalize_event(ev)
    if ref.kind == "slug" and ref.value and len(ref.value) >= MIN_PREFIX:
        market_slugs, events = _prefix_candidates(ref.value, attempt)
        if len(events) == 1:
            full = attempt(lambda: pc.get_event(slug=events[0].slug))
            return normalize_event(full) if full is not None else events[0]
        if len(events) > 1:
            raise _ambiguous(user_input, [e.slug or e.id for e in events])
    # A market reference: return its parent event.
    market = resolve_market(user_input)
    if market.event_slug:
        parent = attempt(lambda: pc.get_event(slug=market.event_slug))
        if parent is not None:
            return normalize_event(parent)
    raise attempt.not_found(user_input)


def search_events(q: str, limit: int = 20, closed: bool = False) -> list[PmEvent]:
    """Full-text search over events (Polymarket's own search endpoint), most-traded first.

    The endpoint mixes in finished events, so open-only searches ask the server for
    active events (filtering a page client-side left only a handful), and pages are
    read until `limit` events are collected."""
    req: dict[str, Any] = {
        "q": q,
        "page_size": min(max(limit, 1), 50),
        "sort": "volume_24hr",
        "keep_closed_markets": 1 if closed else 0,
    }
    if not closed:
        req["events_status"] = "active"
    out: list[PmEvent] = []
    seen: set[str] = set()
    for page in public_client().search(**req):
        for results in page.items:
            for raw in results.events or ():
                e = normalize_event(raw)
                if (closed or not e.closed) and e.id not in seen:
                    seen.add(e.id)
                    out.append(e)
        if len(out) >= limit or not page.items:
            break
    out.sort(
        key=lambda e: e.volume_24h, reverse=True
    )  # pages are only roughly ordered server-side
    return out[:limit]


def list_top_markets(
    *,
    limit: int = 25,
    order: Literal["volume24hr", "liquidityNum", "endDate", "volumeNum"] = "volume24hr",
    min_liquidity: float | None = None,
    end_date_max: str | None = None,
    end_date_min: str | None = None,
    tag_id: int | None = None,
    closed: bool = False,
) -> list[PmMarket]:
    req: dict[str, Any] = {
        "closed": closed,
        "order": order,
        "ascending": order == "endDate",
        "page_size": min(limit, 500),
        "include_tag": True,
    }
    if min_liquidity is not None:
        req["liquidity_num_min"] = min_liquidity
    if end_date_max:
        req["end_date_max"] = end_date_max
    if end_date_min:
        req["end_date_min"] = end_date_min
    if tag_id is not None:
        req["tag_id"] = tag_id
    out: list[PmMarket] = []
    for page in public_client().list_markets(**req):
        out.extend(normalize_market(m) for m in page.items)
        if len(out) >= limit:
            break
    return out[:limit]


def list_events(
    *,
    limit: int = 20,
    tag_slug: str | None = None,
    order: Literal["volume24hr", "liquidity", "endDate"] = "volume24hr",
    end_date_max: str | None = None,
) -> list[PmEvent]:
    req: dict[str, Any] = {
        "closed": False,
        "order": order,
        "ascending": order == "endDate",
        "page_size": min(limit, 500),
    }
    if tag_slug:
        req["tag_slug"] = tag_slug
    if end_date_max:
        req["end_date_max"] = end_date_max
    out: list[PmEvent] = []
    for page in public_client().list_events(**req):
        out.extend(normalize_event(e) for e in page.items)
        if len(out) >= limit or not page.items:
            break
    return out[:limit]


@dataclass
class MarketFetch:
    markets: dict[str, PmMarket] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)  # asked for, not returned
    error: str | None = (
        None  # an API failure: `missing` then says nothing about the markets
    )
    no_answer: bool = False  # the error was the network's, not an answer


def fetch_markets_by_ids(ids: list[str], *, closed: bool | None) -> MarketFetch:
    """Fetch markets by Gamma id, 50 per request.

    closed=True / False filters; closed=None means both. Omitting `closed` is not
    the same thing: Gamma then returns open markets only, so None runs both
    queries. The SDK takes numeric ids only; any other id is reported missing.
    Errors are returned, never swallowed into an empty result."""
    out = MarketFetch()
    numeric = list(dict.fromkeys(int(i) for i in ids if str(i).isdigit()))
    states = [closed] if closed is not None else [False, True]
    try:
        for state in states:
            for i in range(0, len(numeric), 50):
                chunk = numeric[i : i + 50]
                page = (
                    public_client()
                    .list_markets(
                        ids=chunk, closed=state, page_size=len(chunk), include_tag=True
                    )
                    .first_page()
                )
                for raw in page.items:
                    m = normalize_market(raw)
                    out.markets[m.id] = m
    except Exception as err:  # noqa: BLE001 — reported to the caller
        out.error = f"{type(err).__name__}: {err}"[:200]
        out.no_answer = isinstance(err, (TransportError, OSError))
    out.missing = [str(i) for i in dict.fromkeys(ids) if str(i) not in out.markets]
    return out


def fetch_order_book(asset_id: str) -> PmOrderBook:
    return normalize_book(public_client().get_order_book(asset_id=asset_id))


BOOKS_PER_REQUEST = 50


def fetch_order_books(asset_ids: list[str]) -> dict[str, PmOrderBook]:
    """Several books in one request per chunk (the CLOB's POST /books), keyed by
    asset id. An asset the CLOB returns no book for is absent from the result."""
    out: dict[str, PmOrderBook] = {}
    ids = list(dict.fromkeys(asset_ids))
    for i in range(0, len(ids), BOOKS_PER_REQUEST):
        for raw in public_client().get_order_books(
            token_ids=ids[i : i + BOOKS_PER_REQUEST]
        ):
            book = normalize_book(raw)
            out[book.asset_id] = book
    return out


def fetch_executable_price(asset_id: str, side: Literal["buy", "sell"]) -> float | None:
    """Best executable price for buying (`buy`) or selling (`sell`) one asset."""
    return num(
        _attempt(
            lambda: public_client().get_price(
                asset_id=asset_id, side="BUY" if side == "buy" else "SELL"
            )
        )
    )


def fetch_price_history(
    asset_id: str, interval: Literal["1h", "6h", "1d", "1w", "1m", "max"] = "1m"
) -> list[tuple[float, float]]:
    """(epoch seconds, price) points, oldest first."""
    out: list[tuple[float, float]] = []
    for page in public_client().list_price_history(
        asset_id=asset_id, interval=interval
    ):
        for pt in page.items:
            p = num(pt.price)
            if p is not None:
                out.append((pt.timestamp.timestamp(), p))
    return sorted(out)


def list_wallet_positions(wallet: str) -> list[PmPosition]:
    """Public positions for any wallet (Data API). Used by `portfolio` and bankroll math."""
    out: list[PmPosition] = []
    for page in public_client().list_positions(user=wallet, page_size=100):
        for p in page.items:
            size = num(p.current_size) or 0.0
            if size <= 1e-6:
                continue
            out.append(
                PmPosition(
                    asset_id=str(p.asset_id),
                    condition_id=str(p.condition_id),
                    title=p.title or p.slug or str(p.condition_id),
                    slug=p.slug,
                    outcome=p.outcome or "",
                    size=size,
                    avg_price=num(p.avg_price) or 0.0,
                    current_price=num(p.current_price) or 0.0,
                    current_value=num(p.current_value) or 0.0,
                    cost_basis=num(p.entry_cost_usdc) or 0.0,
                    unrealized_pnl=num(p.unrealized_pnl) or 0.0,
                    realized_pnl=num(p.realized_pnl) or 0.0,
                    redeemable=bool(p.redeemable),
                    end_date=p.end_date.isoformat() if p.end_date else None,
                )
            )
    return out
