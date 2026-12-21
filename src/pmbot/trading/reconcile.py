"""Reconcile the local ledger with the exchange (`pmbot sync`). For LIVE, the
exchange and the wallet are the source of truth; the ledger is derived from them.

For every live order that is not final it reads the order from the exchange and
books any newly matched quantity as a fill. Fill ids are `<order id>:<cumulative
matched>`, so running sync twice, or after the post response already booked a
fill, never books the same quantity again. The price of the new quantity comes
from the account's trades for that order when they account for all of it, else
from the order's limit price (marked `price_source = 'order_limit'`).

An order whose submission timed out has no exchange id ('unknown'). sync looks
for it: an open order or a trade on the same token and side, created after the
submission, that no other local order claims. One candidate → linked; several →
left unknown and reported; none after `orders.unknown_grace_seconds` → the order
never took effect on the account and is marked rejected.

Then it compares wallet positions with the local open live positions: a wallet
position with no local counterpart (opened outside pmbot) is imported with the
wallet's average price, so later sells book realized P&L; other differences are
reported, not silently "fixed". Fees are not modelled: fills carry fee = NULL."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ..db import now_sec
from ..db.repo import Row, apply_buy_fill, audit, get_open_positions
from ..polymarket.normalize import num
from ..utils.bot_config import num_setting
from .ledger import (
    fills_for,
    get_order_row,
    orders_needing_sync,
    record_fill,
    status_for,
    update_order,
)


class LiveApi(Protocol):
    def get_order(self, order_id: str) -> Any: ...
    def account_trades(self, asset_id: str, after: int) -> list[Any]: ...
    def open_orders(self) -> list[Any]: ...
    def wallet_positions(self) -> list[Any]: ...
    def resolve_market(self, ref: str) -> Any: ...


class SdkLiveApi:
    """The real exchange, through polymarket-client's SecureClient."""

    def get_order(self, order_id: str) -> Any:
        from ..polymarket.trading import secure_client

        return secure_client().get_order(order_id=order_id)

    def account_trades(self, asset_id: str, after: int) -> list[Any]:
        from ..polymarket.trading import secure_client

        out: list[Any] = []
        for page in secure_client().list_account_trades(
            asset_id=asset_id, after=str(after)
        ):
            out.extend(page.items)
        return out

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


def _legs(trades: list[Any], oid: str) -> list[tuple[float, float]]:
    """(shares, price) of every execution of order `oid` in the account's trades."""
    out: list[tuple[float, float]] = []
    for t in trades:
        if str(getattr(t, "status", "")).upper() == "FAILED":
            continue
        if str(t.taker_order_id) == oid:
            out.append((num(t.size) or 0.0, num(t.price) or 0.0))
        for mo in getattr(t, "maker_orders", ()) or ():
            if str(mo.order_id) == oid:
                out.append((num(mo.matched_amount) or 0.0, num(mo.price) or 0.0))
    return out


def _delta_price(
    db: sqlite3.Connection,
    o: Row,
    oid: str,
    matched: float,
    delta: float,
    limit: float,
    api: LiveApi,
) -> tuple[float, str]:
    try:
        legs = _legs(api.account_trades(o["asset_id"], int(o["created_at"]) - 60), oid)
    except Exception:  # noqa: BLE001 — fall back to the limit price
        legs = []
    total = sum(s for s, _ in legs)
    if legs and abs(total - matched) < 1e-4:
        booked = sum(f["shares"] * f["price"] for f in fills_for(db, o["id"]))
        price = (sum(s * p for s, p in legs) - booked) / delta
        if 0 < price < 1:
            return round(price, 6), "trades"
    return limit, "order_limit"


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
    eo = api.get_order(oid)
    matched = num(eo.size_matched) or 0.0
    original = num(eo.original_size) or o["requested_shares"]
    limit = num(eo.price) or o["limit_price"] or o["bound"]
    delta = matched - o["filled_shares"]
    if delta > 1e-6:
        price, src = _delta_price(db, o, oid, matched, delta, limit, api)
        record_fill(
            db,
            ref,
            fill_id=f"{oid}:{matched:.6f}",
            shares=round(delta, 6),
            price=price,
            price_source=src,
        )
    elif delta < -1e-6:
        audit(
            db,
            "LEDGER_MISMATCH",
            o["market_id"],
            {"order": oid, "local_filled": o["filled_shares"], "exchange": matched},
        )
    status = _status_from_exchange(o, str(eo.status), matched, original)
    update_order(
        db, ref, status=status, note=None if status != o["status"] else o["note"]
    )
    return status


def _resolve_unknown(db: sqlite3.Connection, o: Row, api: LiveApi) -> str:
    after = int(o["created_at"]) - 30
    known = {
        r[0]
        for r in db.execute(
            "SELECT exchange_order_id FROM orders WHERE exchange_order_id IS NOT NULL"
        ).fetchall()
    }
    action = o["action"].upper()
    cands: set[str] = set()
    for x in api.open_orders():
        if (
            x.asset_id == o["asset_id"]
            and str(x.side).upper() == action
            and _ts(x.created_at) >= after
            and x.id not in known
            and (o["limit_price"] is None or abs(x.price - o["limit_price"]) < 1e-9)
        ):
            cands.add(str(x.id))
    for t in api.account_trades(o["asset_id"], after):
        if str(getattr(t, "status", "")).upper() == "FAILED":
            continue
        if str(t.trader_side).upper() == "TAKER":
            if str(t.side).upper() == action and str(t.taker_order_id) not in known:
                cands.add(str(t.taker_order_id))
        else:
            for mo in t.maker_orders:
                if (
                    str(mo.owner) == str(t.owner)
                    and str(mo.side).upper() == action
                    and str(mo.order_id) not in known
                ):
                    cands.add(str(mo.order_id))
    if len(cands) == 1:
        update_order(db, o["id"], exchange_order_id=cands.pop(), status="unknown")
        return reconcile_order(db, o["id"], api)
    if cands:
        update_order(
            db, o["id"], status="unknown", note=f"ambiguous: {', '.join(sorted(cands))}"
        )
        return "unknown"
    grace = num_setting("orders.unknown_grace_seconds")
    if now_sec() - int(o["created_at"]) > grace:
        update_order(
            db,
            o["id"],
            status="rejected",
            note=f"not found on the exchange after {grace:g}s: it never took effect",
        )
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

    @property
    def healthy(self) -> bool:
        return (
            not self.errors
            and not self.mismatches
            and not any(o["status"] == "unknown" for o in self.orders)
        )


def _fill_count(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT COUNT(*) FROM fills").fetchone()[0])


def _import_or_compare(
    db: sqlite3.Connection, api: LiveApi, report: SyncReport
) -> None:
    wallet = api.wallet_positions()
    local = {p["asset_id"]: p for p in get_open_positions(db, False)}
    lag = num_setting("risk.wallet_index_lag_seconds")
    seen: set[str] = set()
    for wp in wallet:
        seen.add(wp.asset_id)
        lp = local.get(wp.asset_id)
        if lp is not None:
            if abs(lp["shares"] - wp.size) > 0.01:
                report.mismatches.append(
                    f"{wp.title}: ledger {lp['shares']:g} shares, wallet {wp.size:g}"
                )
            continue
        try:
            m = api.resolve_market(wp.slug or wp.condition_id)
        except Exception as e:  # noqa: BLE001
            report.mismatches.append(
                f"{wp.title}: in the wallet, not in the ledger, and its market could not be resolved ({e})"
            )
            continue
        side = (
            "yes"
            if wp.asset_id == m.yes.asset_id
            else "no" if wp.asset_id == m.no.asset_id else None
        )
        if side is None:
            report.mismatches.append(
                f"{wp.title}: wallet token is neither outcome of {m.slug}"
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
        db.execute("UPDATE positions SET origin = 'wallet' WHERE id = ?", (row["id"],))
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
        recent = now_sec() - int(lp["opened_at"]) < lag
        report.mismatches.append(
            f"{lp['question'] or lp['market_id']}: {lp['shares']:g} {lp['side'].upper()} in the ledger, not in the wallet"
            + (" (opened recently: the wallet may not show it yet)" if recent else "")
        )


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
    try:
        _import_or_compare(db, api, report)
    except Exception as e:  # noqa: BLE001
        report.errors.append(f"wallet: {type(e).__name__}: {e}")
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
    return report
