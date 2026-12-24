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
from dataclasses import asdict, dataclass
from typing import Any, Literal

from ..db import now_sec
from ..db.repo import audit, find_open_position, snapshot_mode
from ..polymarket.normalize import is_tradable, num, round_to
from ..polymarket.public import fetch_order_book
from ..polymarket.trading import place_limit_order, place_market_order
from ..polymarket.types import PmMarket, Side
from ..risk.circuit_breaker import check_circuit_breaker
from ..risk.exposure import (
    live_held_shares,
    measure_exposure,
    recent_live_buy_shares,
)
from ..risk.mandate import check_mandate
from ..utils.bot_config import num_setting
from . import reconcile
from .ai_policy import AI_SOURCES, check_ai_order
from .bankroll import refresh_risk_snapshot
from .execution import ExecutionEstimate, pretrade_estimate
from .fees import fee_total, fill_fee, params_to_json
from .ledger import (
    create_order,
    fills_for,
    get_order_row,
    record_fill,
    status_for,
    unresolved_orders,
    update_order,
)
from .reconcile import reconcile_order


@dataclass
class OrderRequest:
    market: PmMarket
    side: Side
    action: Literal["buy", "sell"]
    shares: float
    paper: bool
    source: Literal["cli", "agent", "analyze"]
    limit_price: float | None = (
        None  # 0–1; None → marketable order bounded by `slippage`
    )
    slippage: float = 0.02
    model_prob: float | None = None
    market_prob: float | None = None
    # Set by the entry point after the user said yes (agent approval prompt, the
    # analyze "place it?" confirm). AI-originated orders are refused without it.
    approved: bool = False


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


def execute_order(db: sqlite3.Connection, req: OrderRequest) -> OrderOutcome:
    market, side, action = req.market, req.side, req.action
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
    book = fetch_order_book(asset_id)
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
            audit(
                db,
                "ORDER_BLOCKED",
                market.id,
                {"reason": f"account state unavailable: {e}", "mode": mode},
            )
            raise OrderRejectedError(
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

    model_prob = req.model_prob
    if req.source in AI_SOURCES:
        # The AI decision policy runs HERE, not in the caller: no entry point can
        # place an AI-originated order that skipped it.
        if not req.approved:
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
            raise OrderRejectedError("AI order policy: " + "; ".join(decision.reasons))
        if model_prob is None:
            model_prob = decision.model_prob

    if req.paper and action == "sell":
        # The exchange refuses to sell shares you don't hold; the paper ledger must too.
        pos = find_open_position(db, market.id, side, True)
        held = pos["shares"] if pos else 0.0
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
    ref = create_order(
        db,
        {
            "market_id": market.id,
            "slug": market.slug,
            "question": market.question,
            "category": market.category,
            "event_id": market.event_id,
            "asset_id": asset_id,
            "side": side,
            "action": action,
            "order_type": order_type,
            "requested_shares": req.shares,
            "limit_price": req.limit_price,
            "bound": bound,
            "mode": mode,
            "source": req.source,
            "model_prob": model_prob,
            "market_prob": req.market_prob,
            # The fee schedule in force now: fills booked later use it too.
            "fee_schedule": params_to_json(market.fee),
            # What the book said: execution quality measures fills against it.
            "pretrade": json.dumps(pretrade, sort_keys=True),
        },
    )
    intent_id = get_order_row(db, ref)["intent_id"]

    realized_pnl: float | None = None
    paper_note = ""
    if req.paper:
        # Paper fills walk the real book up to the bound (the limit, or touch ±
        # slippage): the same walk analyze sizes with and review estimates with.
        # What the book cannot fill within the bound is not filled, and paper
        # orders never rest: the remainder is cancelled.
        filled_shares = math.floor(est.fillable_shares * 100 + 1e-6) / 100
        filled = filled_shares > 0 and est.gross_vwap is not None
        fill_price = (
            round_to(est.gross_vwap, 4)
            if filled and est.gross_vwap is not None
            else (req.limit_price if req.limit_price is not None else bound)
        )
        partial = filled and filled_shares + 1e-9 < req.shares
        if not filled:
            filled_shares = 0.0
        elif partial:
            paper_note = f" ({filled_shares:g} of {req.shares:g}: the book holds no more within ${bound:.3f})"
        order_id: str | None = f"paper-{now_sec()}-{secrets.token_hex(3)}"
        status = ("partial" if partial else "matched") if filled else "unfilled"
        update_order(db, ref, exchange_order_id=order_id)
        if filled:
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
    else:
        try:
            if req.limit_price is not None:
                result = place_limit_order(
                    asset_id=asset_id,
                    side=action,
                    price=req.limit_price,
                    shares=req.shares,
                )
            else:
                amount = (
                    market_buy_amount(est, req.shares, bound)
                    if action == "buy"
                    else req.shares
                )
                result = place_market_order(
                    asset_id=asset_id, side=action, amount=amount, price_limit=bound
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
                raise OrderRejectedError(f"Exchange rejected the order — {e}") from e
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
            raise OrderRejectedError(f"Exchange rejected the order — {result.error}")
        order_id = result.order_id or None
        status = result.status
        update_order(db, ref, exchange_order_id=order_id)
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
                and order_type == "market"
                and row["filled_shares"] > 0
            ):
                fallback = "filled"  # FAK: what did not match was killed
            update_order(db, ref, status=fallback, note=f"read-back failed: {e}"[:300])
            if fallback == "unknown":
                paper_note = " — fill not confirmed yet: run `pmbot sync`"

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
            TradingNotConfiguredError,
        ),
    )
