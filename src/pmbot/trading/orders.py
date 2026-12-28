"""The ONE place orders are placed. Every path — CLI buy/sell, the analyze
prompt, the agent's trade tool — calls execute_order(), which:
    1. validates the request against the market (tick, min size, tradability)
    2. checks the circuit breaker and the mandate (kill switch + hard caps)
    3. routes to the paper ledger or the live exchange
    4. records the order (orders table) before submitting, then books only what
       executed (fills → positions + trades) and the audit trail.
An order is not a fill: an unfilled or resting order changes no position and
writes no `trades` row. A submission that times out is left 'unknown' and
blocks further orders on the token until `pmbot sync` resolves it.
"""

from __future__ import annotations

import json
import math
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

from ..db import now_sec
from ..db.repo import (
    AccountUnknownError,
    audit,
    find_open_position,
    get_open_positions,
    snapshot_mode,
)
from ..polymarket import access, allowance
from ..polymarket.categories import OTHER, no_entry_reason
from ..polymarket.fresh import fresh_market
from ..polymarket.normalize import is_tradable, market_probability, num, round_to
from ..polymarket.public import fetch_order_book
from ..polymarket.trading import (
    OrderNotSentError,
    place_limit_order,
    place_market_order,
)
from ..polymarket.types import PmMarket, PmOrderBook, Side
from ..research.eligibility import market_timing
from ..risk.circuit_breaker import check_circuit_breaker
from ..risk.exposure import (
    live_held_shares,
    measure_exposure,
    paper_exposure,
    recent_live_buy_shares,
)
from ..risk.mandate import check_mandate, kill_switch_on
from ..utils.bot_config import (
    bool_setting,
    config_problem,
    guarded_settings,
    num_setting,
    pinned_settings,
)
from ..utils.locks import LockTimeoutError, order_lock
from . import reconcile
from .ai_policy import AI_SOURCES, check_ai_order
from .bankroll import paper_balance, refresh_risk_snapshot
from .execution import ExecutionEstimate, pretrade_estimate
from .fees import fee_total, fill_fee, params_to_json
from .ledger import (
    DatabaseBusyError,
    atomic,
    create_order,
    fills_for,
    get_order_row,
    live_buys_since,
    orders_needing_sync,
    record_fill,
    status_for,
    unresolved_orders,
    update_order,
)
from .reconcile import reconcile_order

BUY_LOCK_WAIT = 5.0  # seconds
KILLED = "Kill switch is ON — new exposure is refused"


@dataclass
class OrderRequest:
    market: PmMarket
    side: Side
    action: Literal["buy", "sell"]
    shares: float
    paper: bool
    source: Literal["cli", "agent", "analyze", "runtime"]
    limit_price: float | None = (
        None  # 0–1; None → marketable order bounded by `slippage`
    )
    slippage: float = 0.02
    model_prob: float | None = None
    market_prob: float | None = None
    # Set by the entry point after the user said yes (agent approval prompt, the
    # analyze "place it?" confirm). AI-originated orders are refused without it.
    approved: bool = False
    # A runtime exit: the review's walked bid value per share. Prepare refuses
    # the sell when the walk is worse by more than autonomy.max_exit_slippage.
    exit_reference: float | None = None


@dataclass
class OrderOutcome:
    ok: bool
    paper: bool
    order_id: str | None
    status: str
    side: Side
    action: str
    shares: float
    price: float
    notional: float
    realized_pnl: float | None
    message: str
    requested_shares: float | None = None
    order_ref: int | None = None  # local orders.id
    order_status: str | None = None  # lifecycle status in the local orders table
    # Fees of this order's fills so far (trading/fees.py). fee is the sum of the
    # known fees; fee_source is 'unknown' if any fill's fee is unknown,
    # 'estimated' if all are computed, 'none' when nothing filled.
    fee: float | None = None
    fee_source: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class OrderRejectedError(Exception):
    pass


class ReadFailedError(OrderRejectedError):
    """Something the order needs could not be read while it was prepared. No
    order row exists and nothing was sent."""


class SizeChangedError(OrderRejectedError):
    """The book moved: Kelly now gives fewer shares than the order asks for."""


class OrderUnknownError(OrderRejectedError):
    """The order may or may not be on the exchange (timeout after submit).
    Never resubmit: `pmbot sync` finds it."""


def _on_tick(price: float, tick: float | None) -> bool:
    if not tick:
        return True
    return abs(price / tick - round(price / tick)) < 1e-6


def market_buy_amount(est: ExecutionEstimate, shares: float, bound: float) -> float:
    """The dollars a live market BUY may spend. The SDK sizes market BUYs in
    dollars only, and every better-priced match turns them into more shares, so
    the budget is what the requested shares cost on the book just read (the
    walk up to the bound, rounded UP to the cent so the last share is not cut),
    never shares × bound. A book that changed since can still give a few more
    shares: those are booked as the exchange reports them and audited as
    ORDER_OVERFILL (`trading/ledger.record_fill`)."""
    cost = math.ceil(round(est.gross_cost * 100, 6)) / 100
    return (
        min(cost, math.floor(round(shares * bound * 100, 6)) / 100) if cost > 0 else 0.0
    )


def manual_paper_problem(db: sqlite3.Connection, req: OrderRequest) -> str | None:
    """An evidence epoch measures the paper account as a whole (its drawdown, its
    cash), so nothing but the runtime trades in it. This asks for the epoch in the
    ledger, not for the setting: turning autonomy off does not open a gap."""
    from ..autonomy.epochs import evidence_plan, open_epoch

    if not req.paper or req.source == "runtime":
        return None
    e = open_epoch(db)
    if e is None or not evidence_plan(e["settings_json"]):
        return None
    return (
        f"Manual paper orders are refused during evidence epoch {e['id']}, sells "
        "included: they would change the account it measures. To end the epoch, which "
        "makes it void: `pmbot config autonomy.paper false`, then `pmbot run --paper`"
    )


def autonomy_on() -> bool:
    """The standing approval of runtime orders (roadmap v0.11 §9.3)."""
    return bool_setting("autonomy.paper")


@dataclass(frozen=True)
class PreparedOrder:
    """Everything an order needs from the network and the checks, taken once
    (roadmap v0.11 §4.2). Immutable: commit books exactly this walk."""

    req: OrderRequest
    asset_id: str
    book: PmOrderBook
    fetched_at: float  # time.time() when the book was read
    bound: float
    order_type: Literal["limit", "market"]
    est: ExecutionEstimate
    pretrade: dict[str, Any]
    model_prob: float | None
    mode: str
    report_id: int | None = None  # the report the AI policy checked an entry on
    held_shares: float | None = None  # paper sell: ledger shares held at prepare
    prepared_at: float = 0.0
    # The guarded settings when prepare started: commit refuses a BUY if any of
    # them has changed since.
    guarded: dict[str, Any] = field(default_factory=dict)
    # Live BUY: what the exposure cap and the free cash left when they were read,
    # and the last order the ledger had before that.
    exposure_room: float = math.inf
    cash_room: float = math.inf
    last_ref: int = 0


class CommitRefusedError(OrderRejectedError):
    """commit_prepared re-checked local state and refused: nothing was written.
    `code` is stale_prepare, held_changed, limits_changed, timing, kill_switch,
    settings_changed, not_allowed, evidence_epoch, lock_busy or db_busy."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def execute_order(db: sqlite3.Connection, req: OrderRequest) -> OrderOutcome:
    """Prepare (network and checks) then commit (one transaction for paper)."""
    return commit_prepared(db, prepare_order(db, req))


def prepare_order(db: sqlite3.Connection, req: OrderRequest) -> PreparedOrder:
    """Phase 1: every network call and every check. No ledger write (audit and
    risk-snapshot rows are records, not state). Raises OrderRejectedError."""
    guarded = guarded_settings()
    last_ref = int(db.execute("SELECT COALESCE(MAX(id), 0) FROM orders").fetchone()[0])
    exposure_room = cash_room = math.inf
    if req.source == "runtime":
        # Before any network call: the runtime source is paper-only, and its
        # approval is the standing setting, never the caller's flag.
        if not req.paper:
            raise OrderRejectedError("Runtime orders are paper-only")
        if not autonomy_on():
            raise OrderRejectedError(
                "autonomy.paper is off: the runtime places no orders"
            )
    if manual := manual_paper_problem(db, req):
        raise OrderRejectedError(manual)
    if req.source in AI_SOURCES and req.action == "buy":
        # The caller's market is as old as its analysis. An AI BUY is judged and
        # booked on the market as it is now (roadmap v0.11.1 §3.2).
        now_market, why = fresh_market(req.market.id)
        if now_market is None:
            raise ReadFailedError(f"Cannot read the market now ({why}): not buying")
        req = replace(
            req, market=now_market, market_prob=market_probability(now_market)
        )
        if why := no_entry_reason(now_market.asks_crypto_price):
            unread = now_market.asks_crypto_price is None
            raise (ReadFailedError if unread else OrderRejectedError)(
                f"Not buying: {why}"
            )
    market, side, action = req.market, req.side, req.action
    if req.source != "runtime" and req.paper and action == "buy" and autonomy_on():
        raise OrderRejectedError(
            "Manual paper BUYs are refused while autonomy.paper is on (the runtime owns "
            "the paper account's new positions). Turn it off with "
            "`pmbot config autonomy.paper false`; that ends the current epoch."
        )
    asset_id = market.yes.asset_id if side == "yes" else market.no.asset_id
    if not asset_id:
        raise OrderRejectedError(f"Market has no tradable {side.upper()} asset")
    if not is_tradable(market):
        raise OrderRejectedError(
            "Market is not accepting orders (closed, inactive or paused)"
        )
    if not req.shares > 0:
        raise OrderRejectedError("Share count must be positive")
    if market.min_order_size and req.shares < market.min_order_size and action == "buy":
        raise OrderRejectedError(
            f"Minimum order size for this market is {market.min_order_size:g} shares"
        )
    if req.limit_price is not None:
        if not 0 < req.limit_price < 1:
            raise OrderRejectedError(
                "Price must be between 0 and 1 (e.g. 0.42 for 42¢)"
            )
        if not _on_tick(req.limit_price, market.tick_size):
            raise OrderRejectedError(
                f"Price {req.limit_price} is not on the market's {market.tick_size} tick grid"
            )

    # Worst-case price for caps: the limit, or the current touch ± slippage.
    try:
        book = fetch_order_book(asset_id)
    except Exception as e:
        if req.source != "runtime":
            raise
        raise ReadFailedError(
            f"{side.upper()} order book unavailable ({type(e).__name__}: {e})"
        ) from e
    fetched_at = time.time()
    # A runtime sell is never priced on a crossed book. How long ago the book last
    # changed says nothing: a quiet market's book is old and right (v0.11.1 §6.3).
    if (
        req.source == "runtime"
        and action == "sell"
        and book.best_bid is not None
        and book.best_ask is not None
        and book.best_bid >= book.best_ask
    ):
        raise OrderRejectedError(
            f"The {side.upper()} book is crossed (bid {book.best_bid:g} ≥ ask {book.best_ask:g}): not selling into it"
        )
    touch = book.best_ask if action == "buy" else book.best_bid
    if req.limit_price is None and touch is None:
        raise OrderRejectedError(
            f"No {'asks' if action == 'buy' else 'bids'} on the {side.upper()} book to trade against"
        )
    if req.limit_price is not None:
        bound = req.limit_price
    else:
        assert touch is not None
        bound = round_to(
            (
                min(0.99, touch + req.slippage)
                if action == "buy"
                else max(0.01, touch - req.slippage)
            ),
            2,
        )

    if action == "buy":
        # A BUY is judged on fresh account state of ITS OWN mode: refresh the
        # snapshot now, and fail closed when that is not possible.
        mode = snapshot_mode(req.paper)
        try:
            bankroll = refresh_risk_snapshot(db, req.paper)
        except Exception as e:  # noqa: BLE001 — any failure means unknown state
            if req.source == "runtime" and not isinstance(e, AccountUnknownError):
                raise  # a database or a programming error: the step must fail
            audit(
                db,
                "ORDER_BLOCKED",
                market.id,
                {"reason": f"account state unavailable: {e}", "mode": mode},
            )
            raise ReadFailedError(
                f"Cannot refresh the {mode} account state ({e}); new exposure is blocked"
            ) from e
        if not req.paper:
            # The ledger (daily loss, positions) is derived from the exchange:
            # a live BUY needs a recent, clean reconciliation of it.
            unhealthy = reconcile.live_buy_block_reason(db, asset_id)
            if unhealthy:
                audit(
                    db,
                    "ORDER_BLOCKED",
                    market.id,
                    {"reason": f"not reconciled: {unhealthy}", "asset_id": asset_id},
                )
                raise OrderRejectedError(
                    f"Live account not reconciled: {unhealthy}; new exposure is blocked"
                )
            if why := access.trading_problem():
                audit(db, "ORDER_BLOCKED", market.id, {"reason": why})
                raise OrderRejectedError(f"No live buys: {why}")
            if why := allowance.buy_problem(
                asset_id, market.neg_risk, req.shares, _funds_needed(req, bound)
            ):
                audit(db, "ORDER_BLOCKED", market.id, {"reason": why})
                raise OrderRejectedError(f"No live buys: {why}")
        cb = check_circuit_breaker(db, mode, require_fresh=True)
        if cb.active:
            raise OrderRejectedError(f"Circuit breaker active: {cb.reason}")
    mandate = check_mandate(
        db, action=action, shares=req.shares, price=bound, paper=req.paper
    )
    if not mandate.allowed:
        audit(
            db,
            "ORDER_BLOCKED",
            market.id,
            {
                "reason": mandate.reason,
                "side": side,
                "action": action,
                "shares": req.shares,
                "bound": bound,
            },
        )
        raise OrderRejectedError(mandate.reason)

    if action == "buy":
        # Total exposure of this account, measured on its source of truth (the
        # exchange for live). Unknown state never approves new exposure.
        try:
            exposure = measure_exposure(db, req.paper)
        except Exception as e:  # noqa: BLE001 — any failure means unknown state
            audit(
                db,
                "ORDER_BLOCKED",
                market.id,
                {"reason": f"exposure unavailable: {e}", "source": req.source},
            )
            raise OrderRejectedError(
                f"Cannot measure total exposure ({e}); new exposure is blocked"
            ) from e
        cap = num_setting("mandate.max_total_exposure")
        added = req.shares * bound
        if exposure.total + added > cap + 1e-9:
            reason = (
                f"Total exposure ${exposure.total:.2f} + this order ${added:.2f} "
                f"exceeds the cap of ${cap:.2f}"
            )
            audit(
                db,
                "ORDER_BLOCKED",
                market.id,
                {"reason": reason, "exposure": exposure.to_dict(), "added": added},
            )
            raise OrderRejectedError(reason)
        # Cash: the worst-case cost must fit in what is free. Live cash is also
        # committed to resting BUYs and to submissions whose fate is unknown.
        reserved = exposure.parts.get("open_buy_orders", 0.0) + exposure.parts.get(
            "unknown_orders", 0.0
        )
        free = bankroll.available - reserved
        if added > free + 1e-9:
            reason = (
                f"Insufficient {mode} cash: this order needs up to ${added:.2f}, "
                f"${max(0.0, free):.2f} is free (cash ${bankroll.available:.2f}"
                + (
                    f" − ${reserved:.2f} reserved by open buy orders"
                    if reserved
                    else ""
                )
                + ")"
            )
            audit(
                db,
                "ORDER_BLOCKED",
                market.id,
                {"reason": reason, "cash": bankroll.available, "reserved": reserved},
            )
            raise OrderRejectedError(reason)
        if not req.paper:
            exposure_room, cash_room = cap - exposure.total, free
    elif not req.paper:
        # A live SELL may not exceed the tokens the wallet holds, less those already
        # offered in open sells. The wallet lists new positions late, so shares
        # bought within the index-lag window count as held. If the wallet cannot be
        # read the exchange still refuses an oversell, so a sell (which only
        # reduces exposure) is not blocked.
        try:
            held, offered = live_held_shares(asset_id)
            held += recent_live_buy_shares(db, asset_id)
        except Exception:  # noqa: BLE001
            held = offered = math.inf
        if req.shares > held - offered + 1e-9:
            raise OrderRejectedError(
                f"Wallet holds {held:g} {side.upper()} shares ({offered:g} already offered "
                f"in open sells); cannot sell {req.shares:g}"
            )

    model_prob, report_id = req.model_prob, None
    if req.source in AI_SOURCES:
        # The AI decision policy runs HERE, not in the caller: no entry point can
        # place an AI-originated order that skipped it.
        approved = autonomy_on() if req.source == "runtime" else req.approved
        if not approved:
            raise OrderRejectedError(
                "AI-originated orders need the user's explicit approval"
            )
        decision = check_ai_order(
            db,
            market=market,
            side=side,
            action=action,
            shares=req.shares,
            bound=bound,
            paper=req.paper,
        )
        audit(
            db,
            "AI_POLICY",
            market.id,
            {
                "source": req.source,
                "side": side,
                "action": action,
                "shares": req.shares,
                "bound": bound,
                **decision.summary(),
            },
        )
        if not decision.allowed:
            audit(
                db,
                "ORDER_BLOCKED",
                market.id,
                {"reason": "; ".join(decision.reasons), "source": req.source},
            )
            refused = (
                ReadFailedError
                if decision.read_failed
                else SizeChangedError if decision.over_cap else OrderRejectedError
            )
            raise refused("AI order policy: " + "; ".join(decision.reasons))
        report_id = decision.report_id
        if model_prob is None:
            model_prob = decision.model_prob

    paper_held: float | None = None
    if req.paper and action == "sell":
        # The exchange refuses to sell shares you don't hold; the paper ledger must too.
        # Read from the ledger: a DB error refuses, never a cached number (§6.3).
        try:
            pos = find_open_position(db, market.id, side, True)
        except sqlite3.Error as e:
            raise OrderRejectedError(
                f"Cannot read the paper ledger ({e}): not selling"
            ) from e
        held = pos["shares"] if pos else 0.0
        paper_held = float(held)
        if req.shares > held + 1e-9:
            raise OrderRejectedError(
                f"Paper account holds {held:g} {side.upper()} shares of this market; cannot sell {req.shares:g}"
            )

    mode = snapshot_mode(req.paper)
    if not req.paper:
        pending = unresolved_orders(db, "live", asset_id)
        if pending:
            raise OrderRejectedError(
                f"Order #{pending[0]['id']} on this token has an unknown outcome: it may be "
                "on the exchange. Run `pmbot sync` first — resubmitting could duplicate it."
            )
    order_type = "limit" if req.limit_price is not None else "market"
    # The immediate fill the book allows within the bound — the paper fill, and
    # for live the estimate its fills are compared with. Same book as the caps.
    est, pretrade = pretrade_estimate(
        book, action, req.shares, bound, market.fee, observed_at=now_sec()
    )
    if (
        not req.paper
        and order_type == "market"
        and action == "buy"
        and est.fillable_shares <= 0
    ):
        raise OrderRejectedError(
            f"The {side.upper()} book holds no asks within ${bound:.3f}: nothing to buy at market"
        )
    if req.exit_reference is not None and action == "sell":
        # A runtime exit is priced against the review that called for it (§6.3).
        slip = num_setting("autonomy.max_exit_slippage")
        if est.gross_vwap is None or est.gross_vwap < req.exit_reference - slip - 1e-9:
            got = (
                "no bids within the bound"
                if est.gross_vwap is None
                else f"{est.gross_vwap:.3f}"
            )
            raise OrderRejectedError(
                f"book moved: walked price {got} vs the review's {req.exit_reference:.3f} (max {slip:g} worse)"
            )
    return PreparedOrder(
        req=req,
        asset_id=asset_id,
        book=book,
        fetched_at=fetched_at,
        bound=bound,
        order_type=order_type,  # type: ignore[arg-type]
        est=est,
        pretrade=pretrade,
        model_prob=model_prob,
        mode=mode,
        report_id=report_id,
        held_shares=paper_held,
        prepared_at=time.time(),
        guarded=guarded,
        exposure_room=exposure_room,
        cash_room=cash_room,
        last_ref=last_ref,
    )


CommitHook = Callable[[sqlite3.Connection], str | None]
DecisionHook = Callable[[sqlite3.Connection, "OrderOutcome"], None]


def commit_prepared(
    db: sqlite3.Connection,
    p: PreparedOrder,
    *,
    recheck: CommitHook | None = None,
    on_commit: DecisionHook | None = None,
) -> OrderOutcome:
    """Phase 2. Paper: no network, one transaction (roadmap v0.11 §4.2):
    re-check local state, then the order, its fills, its final status, the
    position change, the audit and (`on_commit`) the decision. A refusal raises
    CommitRefusedError and writes nothing. Live: the order is written
    `submitting` before it is submitted.

    A BUY, paper or live, commits under order.lock with the settings as they are
    on disk then, so no `kill` and no guarded setting write can complete between
    its last check and its commit (roadmap v0.11.1 §4.2). Sells take no lock."""

    def commit() -> OrderOutcome:
        if p.req.paper:
            try:
                return _commit_paper(db, p, recheck, on_commit)
            except DatabaseBusyError as e:
                raise CommitRefusedError("db_busy", str(e)) from e
        return _commit_live(db, p)

    if p.req.action == "sell":
        return commit()
    lock = order_lock(BUY_LOCK_WAIT)
    try:
        lock.__enter__()
    except LockTimeoutError as e:
        raise CommitRefusedError("lock_busy", str(e)) from e
    try:
        with pinned_settings():
            _check_before_buy(db, p)
            return commit()
    finally:
        lock.__exit__(None, None, None)


def _check_before_buy(db: sqlite3.Connection, p: PreparedOrder) -> None:
    if kill_switch_on():
        raise CommitRefusedError("kill_switch", KILLED)
    problem = config_problem()
    if problem:
        raise CommitRefusedError("settings_changed", problem)
    now = guarded_settings()
    changed = sorted(k for k in now if now[k] != p.guarded.get(k))
    if changed:
        raise CommitRefusedError(
            "settings_changed",
            f"{', '.join(changed[:3])} changed after this order was prepared",
        )
    if p.req.source == "runtime":
        from ..autonomy.epochs import epoch_is_current

        if not epoch_is_current(db):
            raise CommitRefusedError(
                "settings_changed",
                "the settings are not those of the current epoch; the next cycle starts a new one",
            )


def _order_row(p: PreparedOrder, **extra: Any) -> dict[str, Any]:
    m, req = p.req.market, p.req
    return {
        "market_id": m.id,
        "slug": m.slug,
        "question": m.question,
        "category": m.category,
        "event_id": m.event_id,
        "asset_id": p.asset_id,
        "side": req.side,
        "action": req.action,
        "order_type": p.order_type,
        "requested_shares": req.shares,
        "limit_price": req.limit_price,
        "bound": p.bound,
        "mode": p.mode,
        "source": req.source,
        "model_prob": p.model_prob,
        "report_id": p.report_id,
        "market_prob": req.market_prob,
        # The fee schedule in force now: fills booked later use it too.
        "fee_schedule": params_to_json(m.fee),
        # What the book said: execution quality measures fills against it.
        "pretrade": json.dumps(p.pretrade, sort_keys=True),
        **extra,
    }


def paper_buy_limits_problem(db: sqlite3.Connection, p: PreparedOrder) -> str | None:
    """The BUY limits re-read from the ledger inside the commit TX: the mandate
    (kill switch, caps, daily loss), total exposure, cash, and for AI sources the
    position and category counts of the risk gate."""
    req, m = p.req, p.req.market
    mandate = check_mandate(
        db, action="buy", shares=req.shares, price=p.bound, paper=True
    )
    if not mandate.allowed:
        return mandate.reason
    added = req.shares * p.bound
    total = paper_exposure(db).total
    cap = num_setting("mandate.max_total_exposure")
    if total + added > cap + 1e-9:
        return f"total exposure ${total:.2f} + ${added:.2f} exceeds ${cap:.2f}"
    cash = max(0.0, paper_balance(db).cash)
    if added > cash + 1e-9:
        return f"needs up to ${added:.2f}, ${cash:.2f} paper cash is free"
    if req.source in AI_SOURCES and not find_open_position(db, m.id, req.side, True):
        open_ = get_open_positions(db, True)
        if len(open_) >= num_setting("risk.max_positions"):
            return f"{len(open_)} open positions (max {num_setting('risk.max_positions'):g})"
        category = m.category or OTHER
        same = sum(1 for x in open_ if (x["category"] or OTHER) == category)
        if same >= num_setting("risk.max_per_category"):
            return f'category "{category}" has {same} open positions'
    return None


def _commit_paper(
    db: sqlite3.Connection,
    p: PreparedOrder,
    recheck: CommitHook | None,
    on_commit: DecisionHook | None,
) -> OrderOutcome:
    req, market, est = p.req, p.req.market, p.est
    max_age = num_setting("risk.max_book_age_seconds")
    if req.source == "runtime":
        max_age = min(max_age, num_setting("autonomy.max_prepare_age_seconds"))
    with atomic(db):
        age = time.time() - p.fetched_at
        if age > max_age:
            raise CommitRefusedError(
                "stale_prepare",
                f"the prepared book is {age:.1f}s old (max {max_age:g}s)",
            )
        if manual := manual_paper_problem(db, req):
            raise CommitRefusedError("evidence_epoch", manual)
        if req.action == "sell":
            pos = find_open_position(db, market.id, req.side, True)
            held = float(pos["shares"]) if pos else 0.0
            if req.shares > held + 1e-9:
                raise CommitRefusedError(
                    "held_changed",
                    f"the ledger holds {held:g} {req.side.upper()} shares now, not {req.shares:g}",
                )
        else:
            if req.source in AI_SOURCES:
                timing = market_timing(market)
                if not timing.research_allowed:
                    raise CommitRefusedError(
                        "timing", f"{timing.status}: {timing.reason}"
                    )
                if why := no_entry_reason(market.asks_crypto_price):
                    raise CommitRefusedError("not_allowed", why)
            problem = paper_buy_limits_problem(db, p)
            if problem is None and recheck is not None:
                problem = recheck(db)
            if problem:
                raise CommitRefusedError("limits_changed", problem)

        # Paper fills walk the prepared book up to the bound (the limit, or
        # touch ± slippage): the same walk analyze sizes with and review estimates
        # with. What it cannot fill within the bound is not filled, and paper
        # orders never rest: the remainder is cancelled.
        filled_shares = math.floor(est.fillable_shares * 100 + 1e-6) / 100
        filled = filled_shares > 0 and est.gross_vwap is not None
        fill_price = (
            round_to(est.gross_vwap, 4)
            if filled and est.gross_vwap is not None
            else (req.limit_price if req.limit_price is not None else p.bound)
        )
        partial = filled and filled_shares + 1e-9 < req.shares
        note = ""
        if not filled:
            filled_shares = 0.0
        elif partial:
            note = f" ({filled_shares:g} of {req.shares:g}: the book holds no more within ${p.bound:.3f})"
        order_id = f"paper-{now_sec()}-{secrets.token_hex(3)}"
        status = ("partial" if partial else "matched") if filled else "unfilled"
        ref = create_order(db, _order_row(p, exchange_order_id=order_id))
        realized_pnl: float | None = None
        if filled:
            intent_id = get_order_row(db, ref)["intent_id"]
            booked = record_fill(
                db,
                ref,
                fill_id=f"{intent_id}:paper",
                shares=filled_shares,
                price=fill_price,
                price_source="paper_book",
                # A paper fill crosses the book: taker at every level it took.
                fee=fill_fee(
                    market.fee,
                    [(sh, px, "taker") for sh, px in _trim(est.matches, filled_shares)],
                ),
            )
            realized_pnl = booked.realized_pnl if booked else None
        update_order(
            db, ref, status=status_for(req.shares, filled_shares, resting=False)
        )
        out = _finish(db, p, ref, order_id, status, realized_pnl, note)
        if on_commit is not None:
            on_commit(db, out)
    return out


def live_limits_problem(db: sqlite3.Connection, p: PreparedOrder) -> str | None:
    """What another order may have changed since this one was prepared, from the
    ledger alone: no network call belongs here. An order on its way, or whose fate is
    unknown, counts as if it had filled."""
    req, m = p.req, p.req.market
    if pending := unresolved_orders(db, "live", p.asset_id):
        return f"order #{pending[0]['id']} on this token has an unknown outcome"
    if req.action == "sell":
        return None
    mandate = check_mandate(
        db, action="buy", shares=req.shares, price=p.bound, paper=False
    )
    if not mandate.allowed:
        return mandate.reason
    since = live_buys_since(db, p.last_ref)
    need = req.shares * p.bound + since
    for room, name in ((p.exposure_room, "exposure cap"), (p.cash_room, "free cash")):
        if need > room + 1e-9:
            return (
                f"${need:.2f} (${since:.2f} of it ordered since) exceeds the "
                f"${max(0.0, room):.2f} the {name} left"
            )
    if req.source not in AI_SOURCES or find_open_position(db, m.id, req.side, False):
        return None
    held = {x["market_id"]: x for x in get_open_positions(db, False)}
    for o in orders_needing_sync(db, "live"):
        if o["action"] == "buy":
            held.setdefault(o["market_id"], o)
    if len(held) >= num_setting("risk.max_positions"):
        return f"{len(held)} open positions (max {num_setting('risk.max_positions'):g})"
    category = m.category or OTHER
    same = sum(1 for x in held.values() if (x["category"] or OTHER) == category)
    if same >= num_setting("risk.max_per_category"):
        return f'category "{category}" has {same} open positions'
    if m.neg_risk and m.event_id:
        for market_id, x in held.items():
            if x["event_id"] == m.event_id and market_id != m.id:
                return "another outcome of this mutually-exclusive event is held"
    return None


def _funds_needed(req: OrderRequest, bound: float) -> float:
    """What the order can take from the wallet: dollars with the fee, or shares."""
    if req.action == "sell":
        return req.shares
    fee = fill_fee(req.market.fee, [(req.shares, bound, "taker")]).fee
    return req.shares * bound + (fee or 0.0)


def _refusal(req: OrderRequest, asset_id: str, bound: float, message: str) -> str:
    """The exchange's words, and for a missing balance or allowance which one it is."""
    if not allowance.refused_for_funds(message):
        return message
    why = allowance.why_refused(
        req.action, asset_id, req.market.neg_risk, _funds_needed(req, bound)
    )
    return f"{message} — {why}"


def _commit_live(db: sqlite3.Connection, p: PreparedOrder) -> OrderOutcome:
    req, market, est = p.req, p.req.market, p.est
    asset_id, side, action, bound = p.asset_id, req.side, req.action, p.bound
    age, max_age = time.time() - p.fetched_at, num_setting("risk.max_book_age_seconds")
    if age > max_age:
        raise CommitRefusedError(
            "stale_prepare", f"the prepared book is {age:.1f}s old (max {max_age:g}s)"
        )
    try:
        with atomic(db):  # sells take no order.lock: this is what keeps two apart
            if problem := live_limits_problem(db, p):
                raise CommitRefusedError("limits_changed", problem)
            ref = create_order(db, _order_row(p))
    except DatabaseBusyError as e:
        raise CommitRefusedError("db_busy", str(e)) from e

    def before_send(oid: str | None) -> None:
        """Runs right before the order leaves. Its id is on disk first: whatever
        happens next, `sync` asks the exchange for exactly this one. Then a BUY looks
        at the kill switch again: signing may have taken minutes since
        `_check_before_buy`."""
        reconcile.expect_order(db, ref, oid)
        # None: the SDK signs in a way order_hash does not know, `sync` must search.
        if not oid:
            audit(db, "ORDER_ID_UNKNOWN", market.id, {"order_ref": ref})
        if action == "buy" and kill_switch_on():
            raise OrderNotSentError(KILLED)

    realized_pnl: float | None = None
    note = ""
    if True:
        try:
            if req.limit_price is not None:
                result = place_limit_order(
                    asset_id=asset_id,
                    side=action,
                    price=req.limit_price,
                    shares=req.shares,
                    before_send=before_send,
                )
            else:
                amount = (
                    market_buy_amount(est, req.shares, bound)
                    if action == "buy"
                    else req.shares
                )
                result = place_market_order(
                    asset_id=asset_id,
                    side=action,
                    amount=amount,
                    price_limit=bound,
                    before_send=before_send,
                )
        except Exception as e:
            if _definitely_not_placed(e):
                update_order(db, ref, status="rejected", note=str(e)[:300])
                audit(
                    db,
                    "ORDER_REJECTED",
                    market.id,
                    {"error": str(e), "order_ref": ref, "side": side, "action": action},
                )
                who = (
                    "The order was not placed"
                    if isinstance(e, OrderNotSentError)
                    else "Exchange rejected the order"
                )
                raise OrderRejectedError(
                    f"{who} — {_refusal(req, asset_id, bound, str(e))}"
                ) from e
            # Timeout / transport failure: the exchange may have accepted it.
            update_order(db, ref, status="unknown", note=str(e)[:300])
            audit(
                db,
                "ORDER_UNKNOWN",
                market.id,
                {"error": str(e), "order_ref": ref, "side": side, "action": action},
            )
            raise OrderUnknownError(
                f"Order #{ref}: the submission outcome is unknown ({type(e).__name__}: {e}). "
                "It may be on the exchange. Run `pmbot sync` — do not resubmit."
            ) from e
        if result.error:
            update_order(db, ref, status="rejected", note=result.error[:300])
            audit(
                db,
                "ORDER_REJECTED",
                market.id,
                {
                    "error": result.error,
                    "order_ref": ref,
                    "side": side,
                    "action": action,
                    "shares": req.shares,
                },
            )
            raise OrderRejectedError(
                "Exchange rejected the order — "
                + _refusal(req, asset_id, bound, result.error)
            )
        order_id = result.order_id or None
        status = result.status
        if order_id:
            reconcile.confirm_order(db, ref, order_id)
        # A matched post reports what changed hands: on a BUY the maker side is
        # pUSD and the taker side is shares; on a SELL the reverse. Book exactly
        # that — never the requested size or an estimated price.
        making, taking = (
            num(result.making_amount) or 0.0,
            num(result.taking_amount) or 0.0,
        )
        if order_id and making > 0 and taking > 0:
            usd, sh = (making, taking) if action == "buy" else (taking, making)
            booked = record_fill(
                db,
                ref,
                fill_id=f"{order_id}:{sh:.6f}",
                shares=round(sh, 6),
                price=round(usd / sh, 6),
                price_source="post_response",
                # Matched at submission = this order crossed the book: taker.
                # One average price stands for the levels it took.
                fee=fill_fee(market.fee, [(round(sh, 6), round(usd / sh, 6), "taker")]),
            )
            realized_pnl = booked.realized_pnl if booked else None
        # Then read the order back: later fills, or the exact filled size when the
        # response had no amounts. If that fails, the order stays to be synced.
        try:
            if not order_id:
                raise RuntimeError("the exchange returned no order id")
            reconcile_order(db, ref)
        except Exception as e:  # noqa: BLE001
            row = get_order_row(db, ref)
            settled = status == "live" and row["filled_shares"] == 0
            fallback = "open" if settled else "unknown"
            if (
                status == "matched"
                and p.order_type == "market"
                and row["filled_shares"] > 0
            ):
                fallback = "filled"  # FAK: what did not match was killed
            update_order(db, ref, status=fallback, note=f"read-back failed: {e}"[:300])
            if fallback == "unknown":
                note = " — fill not confirmed yet: run `pmbot sync`"

    return _finish(db, p, ref, order_id, status, realized_pnl, note)


def _finish(
    db: sqlite3.Connection,
    p: PreparedOrder,
    ref: int,
    order_id: str | None,
    status: str,
    realized_pnl: float | None,
    paper_note: str,
) -> OrderOutcome:
    req, market, bound = p.req, p.req.market, p.bound
    side, action = req.side, req.action
    row = get_order_row(db, ref)
    filled_shares = row["filled_shares"]
    fills = fills_for(db, ref)
    fill_price = (
        round_to(sum(f["shares"] * f["price"] for f in fills) / filled_shares, 4)
        if fills and filled_shares > 0
        else (req.limit_price if req.limit_price is not None else bound)
    )
    notional = round_to(filled_shares * fill_price, 2)
    fee, fee_source = fee_total(fills)
    audit(
        db,
        "PAPER_ORDER" if req.paper else "ORDER_PLACED",
        market.id,
        {
            "source": req.source,
            "side": side,
            "action": action,
            "shares": req.shares,
            "filled_shares": filled_shares,
            "price": fill_price,
            "status": status,
            "order_status": row["status"],
            "orderId": order_id,
            "order_ref": ref,
            "fee": fee,
            "fee_source": fee_source,
        },
    )
    shown = (
        f"{filled_shares:g} {side.upper()} @ ${fill_price:.3f}"
        if filled_shares > 0
        else f"{req.shares:g} {side.upper()} @ ${fill_price:.3f} (nothing filled)"
    )
    return OrderOutcome(
        ok=True,
        paper=req.paper,
        order_id=order_id,
        status=status,
        side=side,
        action=action,
        shares=filled_shares,
        price=fill_price,
        notional=notional,
        realized_pnl=realized_pnl,
        message=f"{'[PAPER] ' if req.paper else ''}{action.upper()} {shown} — {status}{paper_note}",
        requested_shares=req.shares,
        order_ref=ref,
        order_status=row["status"],
        fee=fee,
        fee_source=fee_source,
    )


def _trim(
    matches: tuple[tuple[float, float], ...], shares: float
) -> list[tuple[float, float]]:
    """The first `shares` of a book walk's matches (paper fills are rounded down
    to whole cents of a share, so the walk can hold a sliver more)."""
    out: list[tuple[float, float]] = []
    left = shares
    for sh, px in matches:
        if left <= 1e-9:
            break
        take = min(sh, left)
        out.append((take, px))
        left -= take
    return out


def _definitely_not_placed(e: Exception) -> bool:
    """True only when the error proves the exchange did not accept the order:
    a 4xx rejection (not a timeout) or a failure before anything was sent."""
    from polymarket import errors as pe

    from ..polymarket.trading import TradingNotConfiguredError

    if isinstance(e, pe.RequestRejectedError):
        return 400 <= e.status < 500 and e.status != 408
    return isinstance(
        e,
        (
            pe.UserInputError,
            pe.SigningError,
            pe.CancelledSigningError,
            pe.InsufficientAllowanceError,
            pe.InsufficientLiquidityError,
            pe.RateLimitError,
            OrderNotSentError,
            TradingNotConfiguredError,
        ),
    )
