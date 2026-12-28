"""Reconcile the local ledger with the exchange (`pmbot sync`). For LIVE, the
exchange and the wallet are the source of truth; the ledger is derived from them.

For every live order that is not final it reads the order from the exchange and
books any newly matched quantity as a fill. Fill ids are `<order id>:<cumulative
matched>`, so running sync twice, or after the post response already booked a
fill, never books the same quantity again. The price of the new quantity comes
from the account's trades for that order when they account for all of it, else
from the order's limit price (marked `price_source = 'order_limit'`).

pmbot computes an order's exchange id from its signature and stores it before it
sends the order, so one whose answer was lost is read back by that exact id. Until
the exchange has confirmed the id it is only expected (`expect_order`): when the
exchange does not know it, sync also looks for an open order or a trade on the same
token and side, created around the submission, that no other local order claims. One
candidate → linked; several → left unknown and reported; none in two readings after
`orders.unknown_grace_seconds` → the order never took effect on the account and is
marked rejected.

Then it compares wallet positions with the local open live positions: a wallet
position with no local counterpart (opened outside pmbot) is imported with the
wallet's average price, so later sells book realized P&L; other differences are
reported, not silently "fixed". Fees are priced by trading/fees.py from the order's fee schedule and each
leg's role (taker or maker); see docs/architecture/fees.md."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Protocol

from ..db import now_sec
from ..db.repo import Row, apply_buy_fill, audit, get_open_positions
from ..polymarket.normalize import num
from ..risk.live_guard import check_account
from ..utils.bot_config import bool_setting, num_setting
from .fees import FEE_DECIMALS, FeeQuote, Role, fill_fee, params_from_json
from .ledger import (
    atomic,
    fills_for,
    get_order_row,
    orders_needing_sync,
    record_fill,
    status_for,
    update_order,
)


class LiveApi(Protocol):
    def get_order(self, order_id: str) -> Any: ...
    def account_trades(self, asset_id: str) -> list[Any]: ...
    def open_orders(self) -> list[Any]: ...
    def wallet_address(self) -> str: ...
    def wallet_positions(self) -> list[Any]: ...
    def resolve_market(self, ref: str) -> Any: ...


class SdkLiveApi:
    """The real exchange, through polymarket-client's SecureClient."""

    def get_order(self, order_id: str) -> Any:
        from ..polymarket.trading import secure_client

        return secure_client().get_order(order_id=order_id)

    def account_trades(self, asset_id: str) -> list[Any]:
        """Every trade of the account on one token. No server-side `after` filter:
        the SDK passes it through unvalidated and its format is not documented
        there, so time filtering is done here, on `matched_at`."""
        from ..polymarket.trading import secure_client

        out: list[Any] = []
        for page in secure_client().list_account_trades(asset_id=asset_id):
            out.extend(page.items)
        return out

    def wallet_address(self) -> str:
        from ..polymarket.trading import account_wallet

        return account_wallet()

    def open_orders(self) -> list[Any]:
        from ..polymarket.trading import list_open_orders

        return list(list_open_orders())

    def wallet_positions(self) -> list[Any]:
        from ..polymarket.public import list_wallet_positions
        from ..polymarket.trading import account_wallet

        return list(list_wallet_positions(account_wallet()))

    def resolve_market(self, ref: str) -> Any:
        from ..polymarket.public import resolve_market

        return resolve_market(ref)


# Replaced in tests.
live_api: LiveApi = SdkLiveApi()


def _ts(v: Any) -> float:
    if isinstance(v, datetime):
        return v.timestamp()
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v).timestamp()
        except ValueError:
            return 0.0
    return float(v or 0)


# Quantities closer than this are the same fill (rounding / fee presentation
# between the post response and the order read-back), not a new execution.
FILL_TOLERANCE = 0.01
# An order found on the exchange must have been created this close to pmbot's
# submission to be taken for it.
MATCH_WINDOW_SECONDS = 60
# Two readings this far apart must both miss an order before it is called rejected:
# one can hit an index that is behind.
MISS_GAP_SECONDS = 30


# ── Expected ids ──────────────────────────────────────────────────────────────


def _expected_key(ref: int) -> str:
    return f"live_expected:{ref}"


def expect_order(db: sqlite3.Connection, ref: int, oid: str | None) -> None:
    """The last step each time an order leaves: store the id pmbot computed for it (None:
    not known). Raises OrderNotSentError when signing, or approving an allowance after
    a first refusal, took so long that a `sync` in another process gave the order up,
    or soon may: sent now, it would be on the exchange while the ledger calls it
    rejected."""
    from ..polymarket.trading import OrderNotSentError

    with atomic(db):
        o = get_order_row(db, ref)
        age = now_sec() - int(o["created_at"])
        if o["status"] == "rejected" or age > max(
            num_setting("orders.unknown_grace_seconds"), MISS_GAP_SECONDS
        ):
            raise OrderNotSentError(
                f"order #{ref} was {age}s old before it could be sent: not sent"
            )
        if oid:
            update_order(db, ref, exchange_order_id=oid)
        _set_missed(db, ref, None)


def confirm_order(db: sqlite3.Connection, ref: int, oid: str) -> None:
    """The exchange named the order: its id is the one that counts."""
    with atomic(db):
        o = get_order_row(db, ref)
        have = o["exchange_order_id"]
        if have and str(have).lower() != oid.lower():
            audit(
                db,
                "ORDER_ID_MISMATCH",
                o["market_id"],
                {"order_ref": ref, "computed": have, "exchange": oid},
            )
        update_order(db, ref, exchange_order_id=oid)
        db.execute("DELETE FROM meta WHERE key = ?", (_expected_key(ref),))


def _set_missed(db: sqlite3.Connection, ref: int, at: int | None) -> None:
    db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (_expected_key(ref), json.dumps(at)),
    )


def _missed(db: sqlite3.Connection, ref: int) -> tuple[bool, int | None]:
    """(is the order's id only expected, when a reading first missed it)."""
    row = db.execute(
        "SELECT value FROM meta WHERE key = ?", (_expected_key(ref),)
    ).fetchone()
    return row is not None, json.loads(row[0]) if row else None


def _never_took_effect(db: sqlite3.Connection, o: Row, grace: float) -> bool:
    """The exchange has no trace of it now. True at the second such reading."""
    now = now_sec()
    if now - int(o["created_at"]) <= grace:
        return False
    first = _missed(db, o["id"])[1]
    if first is None:
        _set_missed(db, o["id"], now)
        return False
    return now - first >= MISS_GAP_SECONDS


def _trades_since(api: LiveApi, asset_id: str, since: float) -> list[Any]:
    out = []
    for t in api.account_trades(asset_id):
        at = getattr(t, "matched_at", None)
        if at is None or _ts(at) >= since:
            out.append(t)
    return out


@dataclass
class _Leg:
    shares: float
    price: float
    role: Role  # this order's side of the match
    fee_rate_bps: float | None  # as the exchange reports it on the trade


def _legs(trades: list[Any], oid: str) -> list[_Leg]:
    """Every execution of order `oid` in the account's trades: as the taker
    (`taker_order_id`) or as one of the makers (`maker_orders`)."""
    out: list[_Leg] = []
    for t in trades:
        if str(getattr(t, "status", "")).upper() == "FAILED":
            continue
        if str(t.taker_order_id) == oid:
            out.append(
                _Leg(
                    num(t.size) or 0.0,
                    num(t.price) or 0.0,
                    "taker",
                    num(getattr(t, "fee_rate_bps", None)),
                )
            )
        for mo in getattr(t, "maker_orders", ()) or ():
            if str(mo.order_id) == oid:
                out.append(
                    _Leg(
                        num(mo.matched_amount) or 0.0,
                        num(mo.price) or 0.0,
                        "maker",
                        num(getattr(mo, "fee_rate_bps", None)),
                    )
                )
    return out


def _delta_price(
    db: sqlite3.Connection,
    o: Row,
    oid: str,
    matched: float,
    delta: float,
    limit: float,
    api: LiveApi,
) -> tuple[float, str, FeeQuote]:
    """Price and fee of the `delta` shares filled since the last booking. When the
    account's trades account for all `matched` shares, both come from them (minus
    what is already booked); otherwise the limit price, priced as a taker."""
    params = params_from_json(o["fee_schedule"])
    try:
        legs = _legs(_trades_since(api, o["asset_id"], int(o["created_at"]) - 60), oid)
    except Exception:  # noqa: BLE001 — fall back to the limit price
        legs = []
    total = sum(leg.shares for leg in legs)
    if legs and abs(total - matched) < 1e-4:
        booked = fills_for(db, o["id"])
        price = (
            sum(leg.shares * leg.price for leg in legs)
            - sum(f["shares"] * f["price"] for f in booked)
        ) / delta
        if 0 < price < 1:
            bps = sorted(
                {leg.fee_rate_bps for leg in legs if leg.fee_rate_bps is not None}
            )
            all_legs = fill_fee(
                params,
                [(leg.shares, leg.price, leg.role) for leg in legs],
                extra={"trade_fee_rate_bps": bps},
            )
            return round(price, 6), "trades", _minus_booked(all_legs, booked)
    fee = fill_fee(params, [(delta, limit, "taker")], role_assumed=True)
    return limit, "order_limit", fee


def _minus_booked(all_legs: FeeQuote, booked: list[Row]) -> FeeQuote:
    """The fee of the new shares: the fee of every leg less the fees already
    booked for this order. Unknown if any of those is unknown."""
    if all_legs.fee is None or any(f["fee"] is None for f in booked):
        return FeeQuote(
            None,
            "unknown",
            {**all_legs.detail, "reason": "earlier fills have an unknown fee"},
        )
    already = sum(f["fee"] for f in booked)
    return FeeQuote(
        round(max(0.0, all_legs.fee - already), FEE_DECIMALS),
        all_legs.source,
        all_legs.detail,
    )


def _final(st: str) -> bool:
    st = st.upper()
    return any(k in st for k in ("CANCEL", "INVALID", "UNMATCHED", "EXPIR", "MATCHED"))


def _status_from_exchange(o: Row, st: str, matched: float, original: float) -> str:
    st = st.upper()
    if "CANCEL" in st or "INVALID" in st or "UNMATCHED" in st:
        return "filled" if matched >= original - 1e-6 else "cancelled"
    if "EXPIR" in st:
        return "filled" if matched >= original - 1e-6 else "expired"
    if "MATCHED" in st:
        return "filled"
    return status_for(original, matched, resting=True)  # LIVE / DELAYED / other


def reconcile_order(
    db: sqlite3.Connection, ref: int, api: LiveApi | None = None
) -> str:
    """Bring one live order up to date with the exchange. Returns its new status."""
    api = api or live_api
    o = get_order_row(db, ref)
    oid = o["exchange_order_id"]
    if not oid:
        return _resolve_unknown(db, o, api)
    try:
        eo = api.get_order(oid)
    except Exception as e:
        if getattr(e, "status", None) != 404 or not _missed(db, ref)[0]:
            raise
        # Its answer was lost, and the exchange does not know the expected id.
        found = _from_trades(o, api)
        if found is None:
            return _resolve_unknown(db, o, api)
        eo = found
    else:
        confirm_order(db, ref, oid)
    matched = num(eo.size_matched) or 0.0
    original = num(eo.original_size) or o["requested_shares"]
    limit = num(eo.price) or o["limit_price"] or o["bound"]
    # Another process (a second `sync`, the auto-sync before a BUY) may book
    # this order while this one waits on the network. The delta is therefore
    # decided again under the write lock, against the ledger as it is then: the
    # exchange is read outside the transaction, the ledger only inside it.
    for _ in range(3):
        seen = o["filled_shares"]
        delta = matched - seen
        if delta <= FILL_TOLERANCE:
            break
        price, src, fee = _delta_price(db, o, oid, matched, delta, limit, api)
        with atomic(db):
            o = get_order_row(db, ref)
            if abs(o["filled_shares"] - seen) > 1e-9:
                continue  # booked meanwhile: price the new delta again
            record_fill(
                db,
                ref,
                fill_id=f"{oid}:{matched:.6f}",
                shares=round(delta, 6),
                price=price,
                price_source=src,
                fee=fee,
            )
        break
    with atomic(db):
        o = get_order_row(db, ref)
        if matched < o["filled_shares"] - FILL_TOLERANCE:
            # The ledger holds more than this snapshot: either the snapshot is
            # older than one already booked, or the ledger is wrong. Either way
            # it must not move the order's status backwards. A final exchange
            # status (cancelled, expired, matched) is still final.
            audit(
                db,
                "LEDGER_MISMATCH",
                o["market_id"],
                {"order": oid, "local_filled": o["filled_shares"], "exchange": matched},
            )
            if not _final(str(eo.status)):
                return str(o["status"])
            matched = o["filled_shares"]
        status = _status_from_exchange(o, str(eo.status), matched, original)
        update_order(
            db, ref, status=status, note=None if status != o["status"] else o["note"]
        )
    return status


def _from_trades(o: Row, api: LiveApi) -> Any:
    """The order as the account's trades show it, or None if they do not. Trades may
    still be coming in, so it is only final once the grace time is over."""
    since = int(o["created_at"]) - MATCH_WINDOW_SECONDS
    trades = _trades_since(api, o["asset_id"], since)
    matched = sum(leg.shares for leg in _legs(trades, o["exchange_order_id"]))
    if matched <= 0:
        return None
    age = now_sec() - int(o["created_at"])
    over = age > num_setting("orders.unknown_grace_seconds")
    return SimpleNamespace(
        size_matched=matched,
        original_size=o["requested_shares"],
        price=o["bound"],
        status="CANCELED" if over else "LIVE",
    )


def _matches_intent(o: Row, eo: Any) -> bool:
    """Is exchange order `eo` the one pmbot tried to submit as `o`? Same token,
    side and price (the limit, or the market order's price cap), a limit
    order's size, and created within MATCH_WINDOW_SECONDS of the submission."""
    try:
        if str(eo.asset_id) != o["asset_id"]:
            return False
        if str(eo.side).upper() != o["action"].upper():
            return False
        created = _ts(eo.created_at)
        if abs(created - int(o["created_at"])) > MATCH_WINDOW_SECONDS:
            return False
        price = num(eo.price) or 0.0
        if o["order_type"] == "limit":
            size = num(eo.original_size) or 0.0
            return (
                abs(price - (o["limit_price"] or 0.0)) < 1e-9
                and abs(size - o["requested_shares"]) < FILL_TOLERANCE
            )
        return abs(price - o["bound"]) < 1e-6
    except AttributeError:
        return False


def _resolve_unknown(db: sqlite3.Connection, o: Row, api: LiveApi) -> str:
    """Find the exchange order a timed-out submission became, if any. Candidate
    ids come from open orders and from the account's trades on the token (taker
    legs, and maker legs of this wallet); each is read back and kept only if it
    matches the intent (`_matches_intent`), so orders placed elsewhere — the web
    UI, another bot — are not taken for it."""
    since = int(o["created_at"]) - MATCH_WINDOW_SECONDS
    known = {
        r[0]
        for r in db.execute(
            "SELECT exchange_order_id FROM orders WHERE exchange_order_id IS NOT NULL"
        ).fetchall()
    } - {o["exchange_order_id"]}
    wallet = api.wallet_address().lower()
    ids: set[str] = {
        str(x.id) for x in api.open_orders() if x.asset_id == o["asset_id"]
    }
    for t in _trades_since(api, o["asset_id"], since):
        if str(getattr(t, "status", "")).upper() == "FAILED":
            continue
        if str(t.trader_side).upper() == "TAKER":
            ids.add(str(t.taker_order_id))
        for mo in getattr(t, "maker_orders", ()) or ():
            if str(mo.maker_address).lower() == wallet:
                ids.add(str(mo.order_id))
    cands = sorted(i for i in ids - known if _matches_intent(o, api.get_order(i)))
    if len(cands) == 1:
        confirm_order(db, o["id"], cands[0])
        update_order(db, o["id"], status="unknown")
        return reconcile_order(db, o["id"], api)
    if cands:
        update_order(
            db, o["id"], status="unknown", note=f"ambiguous: {', '.join(cands)}"
        )
        return "unknown"
    grace = num_setting("orders.unknown_grace_seconds")
    if _never_took_effect(db, o, grace):
        update_order(
            db,
            o["id"],
            status="rejected",
            note=f"not found on the exchange after {grace:g}s: it never took effect",
        )
        db.execute("DELETE FROM meta WHERE key = ?", (_expected_key(o["id"]),))
        return "rejected"
    update_order(db, o["id"], status="unknown")
    return "unknown"


@dataclass
class SyncReport:
    mode: str
    orders: list[dict[str, Any]] = field(default_factory=list)
    fills_booked: int = 0
    imported: list[dict[str, Any]] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)  # redeemable wallet positions
    # token → why the ledger and the wallet disagree on it (live BUYs of that
    # token are refused until a sync finds them in agreement)
    mismatch_assets: dict[str, str] = field(default_factory=dict)
    # differences explained by trades within the wallet-index lag: not mismatches
    pending: list[str] = field(default_factory=list)
    stopped: str | None = None  # why this sync turned the kill switch on

    @property
    def healthy(self) -> bool:
        return (
            not self.errors
            and not self.mismatches
            and not any(o["status"] == "unknown" for o in self.orders)
        )

    def mismatch(self, asset_id: str, message: str) -> None:
        self.mismatches.append(message)
        self.mismatch_assets[asset_id] = message


def _fill_count(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT COUNT(*) FROM fills").fetchone()[0])


def _recently_traded(db: sqlite3.Connection, asset_id: str) -> bool:
    """A live fill of this token within the wallet-index lag: the wallet may not
    reflect it yet, so a size difference is expected for a while."""
    since = now_sec() - int(num_setting("risk.wallet_index_lag_seconds"))
    return (
        db.execute(
            "SELECT 1 FROM trades WHERE paper = 0 AND asset_id = ? AND timestamp >= ? LIMIT 1",
            (asset_id, since),
        ).fetchone()
        is not None
    )


def _import_or_compare(
    db: sqlite3.Connection, api: LiveApi, report: SyncReport
) -> list[Any]:
    """Returns the wallet's positions."""
    wallet = api.wallet_positions()
    local = {p["asset_id"]: p for p in get_open_positions(db, False)}
    lag = num_setting("risk.wallet_index_lag_seconds")
    seen: set[str] = set()
    for wp in wallet:
        seen.add(wp.asset_id)
        if getattr(wp, "redeemable", False):
            # Resolved market: nothing left to trade, only to redeem. Not imported
            # as an open position, and not a mismatch.
            report.resolved.append(wp.title)
            continue
        lp = local.get(wp.asset_id)
        if lp is not None:
            if abs(lp["shares"] - wp.size) > 0.01:
                msg = f"{wp.title}: ledger {lp['shares']:g} shares, wallet {wp.size:g}"
                if _recently_traded(db, wp.asset_id):
                    report.pending.append(
                        msg + " (traded recently: the wallet may lag)"
                    )
                else:
                    report.mismatch(wp.asset_id, msg)
            continue
        try:
            m = api.resolve_market(wp.slug or wp.condition_id)
        except Exception as e:  # noqa: BLE001
            report.mismatch(
                wp.asset_id,
                f"{wp.title}: in the wallet, not in the ledger, and its market could not be resolved ({e})",
            )
            continue
        side = (
            "yes"
            if wp.asset_id == m.yes.asset_id
            else "no" if wp.asset_id == m.no.asset_id else None
        )
        if side is None:
            report.mismatch(
                wp.asset_id, f"{wp.title}: wallet token is neither outcome of {m.slug}"
            )
            continue
        row = apply_buy_fill(
            db,
            {
                "market_id": m.id,
                "slug": m.slug,
                "question": m.question,
                "category": m.category,
                "event_id": m.event_id,
                "asset_id": wp.asset_id,
                "side": side,
                "shares": wp.size,
                "price": wp.avg_price,
                "paper": False,
                "model_prob": None,
                "market_prob": None,
            },
        )
        # Bought outside pmbot: the entry fees are not known here.
        db.execute(
            "UPDATE positions SET origin = 'wallet', fees_unknown = 1 WHERE id = ?",
            (row["id"],),
        )
        report.imported.append(
            {
                "market": m.slug,
                "side": side,
                "shares": wp.size,
                "avg_price": wp.avg_price,
            }
        )
    for asset, lp in local.items():
        if asset in seen:
            continue
        msg = f"{lp['question'] or lp['market_id']}: {lp['shares']:g} {lp['side'].upper()} in the ledger, not in the wallet"
        if now_sec() - int(lp["opened_at"]) < lag or _recently_traded(db, asset):
            report.pending.append(
                msg + " (traded recently: the wallet may not show it yet)"
            )
        else:
            report.mismatch(asset, msg)
    return wallet


def sync_live(db: sqlite3.Connection, api: LiveApi | None = None) -> SyncReport:
    api = api or live_api
    report = SyncReport("live")
    before = _fill_count(db)
    for o in orders_needing_sync(db, "live"):
        try:
            status = reconcile_order(db, o["id"], api)
        except Exception as e:  # noqa: BLE001 — reported, the rest still syncs
            report.errors.append(f"order #{o['id']}: {type(e).__name__}: {e}")
            status = get_order_row(db, o["id"])["status"]
        row = get_order_row(db, o["id"])
        report.orders.append(
            {
                "id": o["id"],
                "exchange_order_id": row["exchange_order_id"],
                "from": o["status"],
                "status": status,
                "filled_shares": row["filled_shares"],
                "requested_shares": row["requested_shares"],
                "note": row["note"],
            }
        )
    report.fills_booked = _fill_count(db) - before
    wallet: list[Any] | None = None
    open_orders: list[Any] | None = None
    try:
        wallet = _import_or_compare(db, api, report)
        if bool_setting("live.dedicated_wallet"):
            open_orders = api.open_orders()
    except Exception as e:  # noqa: BLE001
        report.errors.append(f"wallet: {type(e).__name__}: {e}")
    report.stopped = check_account(
        db,
        now=now_sec(),
        mismatches=report.mismatch_assets,
        imported=report.imported,
        open_orders=open_orders,
        wallet=wallet,
    )
    audit(
        db,
        "SYNC",
        None,
        {
            "mode": "live",
            "orders": len(report.orders),
            "fills_booked": report.fills_booked,
            "imported": len(report.imported),
            "mismatches": report.mismatches,
            "errors": report.errors,
        },
    )
    if not report.errors:
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_live_sync', ?)",
            (str(now_sec()),),
        )
    _record_health(db, report)
    return report


# ── Reconciliation health: may a live BUY rely on the ledger? ─────────────────

_HEALTH_KEY = "live_sync_health"


@dataclass
class SyncHealth:
    at: int
    errors: list[str]
    mismatch_assets: dict[str, str]


def _record_health(db: sqlite3.Connection, report: SyncReport) -> None:
    value = json.dumps(
        {
            "at": now_sec(),
            "errors": report.errors,
            "mismatch_assets": report.mismatch_assets,
        }
    )
    db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (_HEALTH_KEY, value)
    )
    db.commit()


def read_sync_health(db: sqlite3.Connection) -> SyncHealth | None:
    row = db.execute("SELECT value FROM meta WHERE key = ?", (_HEALTH_KEY,)).fetchone()
    if row is None:
        return None
    try:
        d = json.loads(row[0])
        return SyncHealth(
            int(d["at"]),
            list(d.get("errors") or []),
            dict(d.get("mismatch_assets") or {}),
        )
    except (ValueError, KeyError, TypeError):
        return None  # unreadable = never synced: fail closed


def _usable(h: SyncHealth | None, asset_id: str) -> bool:
    if h is None or h.errors or asset_id in h.mismatch_assets:
        return False
    return now_sec() - h.at <= num_setting("orders.max_sync_age_seconds")


def live_buy_block_reason(db: sqlite3.Connection, asset_id: str) -> str | None:
    """Why a live BUY of `asset_id` must not go ahead on the current ledger, or
    None. The ledger is derived from the exchange: a BUY needs a sync at most
    `orders.max_sync_age_seconds` old that read the exchange without errors and
    found the ledger and wallet in agreement on this token. With
    `orders.auto_sync` (default) a stale or unclean state triggers a sync first."""
    h = read_sync_health(db)
    if not _usable(h, asset_id) and bool_setting("orders.auto_sync"):
        try:
            sync_live(db)
        except Exception as e:  # noqa: BLE001 — a failed sync is unknown state
            return f"the automatic `pmbot sync` failed ({type(e).__name__}: {e})"
        h = read_sync_health(db)
    if h is None:
        return "the live account has never been reconciled: run `pmbot sync`"
    if h.errors:
        return "the last `pmbot sync` could not read the exchange: " + "; ".join(
            h.errors[:3]
        )
    if asset_id in h.mismatch_assets:
        return (
            f"the ledger and the wallet disagree on this token ({h.mismatch_assets[asset_id]}). "
            "Buys of it stay blocked until `pmbot sync` finds them in agreement"
        )
    age = now_sec() - h.at
    max_age = num_setting("orders.max_sync_age_seconds")
    if age > max_age:
        return (
            f"the last `pmbot sync` is {age}s old (limit {max_age:g}s, "
            "`orders.max_sync_age_seconds`): run `pmbot sync`"
        )
    return None
