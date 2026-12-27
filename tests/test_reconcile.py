"""Orders vs fills, timeout recovery and `sync` against a fake exchange."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest
from polymarket.errors import RequestRejectedError, TransportError

import pmbot.risk.exposure as exposure_mod
import pmbot.trading.reconcile as reconcile_mod
from conftest import make_market
from pmbot.db import create_db, now_sec
from pmbot.db.repo import get_open_positions, realized_pnl_today, recent_trades
from pmbot.trading import orders
from pmbot.trading.ledger import (
    create_order,
    fills_for,
    get_order_row,
    record_fill,
    unresolved_orders,
)
from pmbot.trading.orders import (
    OrderRejectedError,
    OrderUnknownError,
    execute_order,
)
from pmbot.trading.reconcile import sync_live
from pmbot.utils.bot_config import set_bot_setting
from test_paper_depth import req

BIDS = [("0.48", "100000")]
ASKS = [("0.50", "100000")]


class FakeExchange:
    """Orders by id, the account's trades and the wallet — what sync reads."""

    def __init__(self) -> None:
        self.orders: dict[str, Any] = {}
        self.trades: list[Any] = []
        self.open: list[Any] = []
        self.wallet: list[Any] = []
        self.markets: dict[str, Any] = {}

    def set_order(
        self,
        oid: str,
        *,
        status: str,
        matched: float,
        size: float,
        price: float,
        side: str = "BUY",
        asset_id: str = "yes-asset",
        created_at: datetime | None = None,
    ) -> None:
        self.orders[oid] = NS(
            status=status,
            size_matched=matched,
            original_size=size,
            price=price,
            side=side,
            asset_id=asset_id,
            created_at=created_at or datetime.now(UTC),
        )

    def get_order(self, order_id: str) -> Any:
        if order_id not in self.orders:
            raise RequestRejectedError("not found", status=404)
        return self.orders[order_id]

    def account_trades(self, asset_id: str) -> list[Any]:
        return [t for t in self.trades if t.asset_id == asset_id]

    def wallet_address(self) -> str:
        return "0xME"

    def open_orders(self) -> list[Any]:
        return self.open

    def wallet_positions(self) -> list[Any]:
        return self.wallet

    def resolve_market(self, ref: str) -> Any:
        return self.markets[ref]


def taker_trade(oid: str, size: float, price: float, side: str = "BUY") -> Any:
    return NS(
        id=f"t-{oid}-{size}",
        asset_id="yes-asset",
        taker_order_id=oid,
        trader_side="TAKER",
        side=side,
        size=size,
        price=price,
        status="CONFIRMED",
        owner="me",
        maker_orders=(),
        matched_at=datetime.now(UTC),
    )


def maker_trade(oid: str, size: float, price: float, maker: str = "0xme") -> Any:
    """Someone else's taker order hit our resting order `oid`."""
    return NS(
        id=f"m-{oid}-{size}",
        asset_id="yes-asset",
        taker_order_id="their-order",
        trader_side="MAKER",
        side="SELL",
        size=size,
        price=price,
        status="CONFIRMED",
        owner="them",
        maker_orders=(
            NS(order_id=oid, maker_address=maker, matched_amount=size, price=price),
        ),
        matched_at=datetime.now(UTC),
    )


@pytest.fixture
def ex(
    monkeypatch: pytest.MonkeyPatch,
    live_account: Any,
    stub_book: Any,
) -> FakeExchange:
    stub_book(BIDS, ASKS)
    fake = FakeExchange()
    monkeypatch.setattr(reconcile_mod, "live_api", fake)
    monkeypatch.setattr(exposure_mod, "live_sources", lambda: ([], []))
    return fake


def post(monkeypatch: pytest.MonkeyPatch, **resp: Any) -> list[dict[str, Any]]:
    """Make the next live limit order post return `resp` (or raise resp['raise'])."""
    sent: list[dict[str, Any]] = []

    def place(**kw: Any) -> Any:
        sent.append(kw)
        if "raise" in resp:
            raise resp["raise"]
        base = {
            "order_id": "o1",
            "status": "live",
            "making_amount": None,
            "taking_amount": None,
            "error": None,
            "raw": None,
        }
        return NS(**{**base, **resp})

    monkeypatch.setattr(orders, "place_limit_order", place)
    return sent


def live_buy(db: Any, shares: float = 100, price: float = 0.5) -> Any:
    return execute_order(db, req(paper=False, shares=shares, limit_price=price))


class TestOrdersAreNotFills:
    def test_paper_unfilled_order_writes_no_trade(self, stub_book: Any) -> None:
        stub_book([("0.48", "100")], [("0.52", "100")])
        db = create_db(":memory:")
        o = execute_order(db, req(limit_price=0.45))
        assert o.status == "unfilled" and o.shares == 0
        assert recent_trades(db, 5, True) == []
        assert get_order_row(db, o.order_ref)["status"] == "cancelled"

    def test_resting_live_order_books_nothing(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)  # accepted, resting
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        db = create_db(":memory:")
        o = live_buy(db)
        assert o.order_status == "open" and o.shares == 0
        assert recent_trades(db, 5, False) == [] and get_open_positions(db, False) == []

    def test_a_fill_id_is_booked_once(self, stub_book: Any) -> None:
        db = create_db(":memory:")
        ref = create_order(
            db,
            {
                "market_id": "501",
                "asset_id": "yes-asset",
                "side": "yes",
                "action": "buy",
                "order_type": "limit",
                "requested_shares": 10,
                "limit_price": 0.5,
                "bound": 0.5,
                "mode": "paper",
                "source": "cli",
            },
        )
        assert record_fill(
            db, ref, fill_id="f1", shares=10, price=0.5, price_source="x"
        )
        assert not record_fill(
            db, ref, fill_id="f1", shares=10, price=0.5, price_source="x"
        )
        assert get_open_positions(db, True)[0]["shares"] == 10
        assert len(recent_trades(db, 5, True)) == 1
        assert get_order_row(db, ref)["filled_shares"] == 10


class TestLifecycle:
    def test_partial_then_full_fill_through_sync_is_idempotent(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        db = create_db(":memory:")
        o = live_buy(db)
        ex.set_order("o1", status="LIVE", matched=40, size=100, price=0.5)
        ex.trades = [taker_trade("o1", 40, 0.49)]
        r = sync_live(db)
        assert r.orders[0]["status"] == "partially_filled" and r.fills_booked == 1
        assert get_open_positions(db, False)[0]["shares"] == 40
        assert fills_for(db, o.order_ref)[0]["price"] == pytest.approx(0.49)
        assert sync_live(db).fills_booked == 0  # idempotent
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        ex.trades.append(taker_trade("o1", 60, 0.5))
        r = sync_live(db)
        assert r.orders[0]["status"] == "filled"
        pos = get_open_positions(db, False)[0]
        assert pos["shares"] == 100
        assert pos["avg_price"] == pytest.approx((40 * 0.49 + 60 * 0.5) / 100)
        assert sum(t["shares"] for t in recent_trades(db, 10, False)) == 100
        assert sync_live(db).orders == []  # nothing left to sync

    def test_cancel_after_partial_keeps_the_fills(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        db = create_db(":memory:")
        o = live_buy(db)
        ex.set_order("o1", status="CANCELED", matched=25, size=100, price=0.5)
        sync_live(db)
        row = get_order_row(db, o.order_ref)
        assert row["status"] == "cancelled" and row["filled_shares"] == 25
        assert fills_for(db, o.order_ref)[0]["price_source"] == "order_limit"
        assert get_open_positions(db, False)[0]["shares"] == 25

    def test_matched_post_is_booked_once_with_its_real_amounts(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # BUY: maker side is pUSD (48), taker side is shares (100) → 0.48 each.
        post(monkeypatch, status="matched", making_amount="48", taking_amount="100")
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        db = create_db(":memory:")
        o = live_buy(db)
        assert o.shares == 100 and o.price == pytest.approx(0.48)
        assert o.order_status == "filled"
        assert len(fills_for(db, o.order_ref)) == 1
        assert sync_live(db).fills_booked == 0

    def test_restart_resumes_reconciliation(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        path = str(tmp_path / "bot.db")
        db = create_db(path)
        live_buy(db)
        db.close()
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        db2 = create_db(path)  # a new process
        assert sync_live(db2).orders[0]["status"] == "filled"
        assert get_open_positions(db2, False)[0]["shares"] == 100


class TestTimeouts:
    def test_timeout_is_unknown_blocks_duplicates_and_counts_worst_case(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = post(monkeypatch, **{"raise": TransportError("read timed out")})
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError, match="do not resubmit"):
            live_buy(db)
        assert unresolved_orders(db, "live")[0]["status"] == "unknown"
        assert exposure_mod.live_exposure(db).parts["unknown_orders"] == pytest.approx(
            50
        )
        with pytest.raises(OrderRejectedError, match="unknown outcome"):
            live_buy(db, shares=10)
        assert len(sent) == 1  # never resubmitted
        assert get_open_positions(db, False) == []

    def test_sync_links_the_order_it_finds_on_the_exchange(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, **{"raise": TransportError("read timed out")})
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError):
            live_buy(db)
        ex.open = [
            NS(
                id="found",
                asset_id="yes-asset",
                side="BUY",
                price=0.5,
                size=100,
                filled=30,
                created_at=datetime.now(UTC).isoformat(),
            )
        ]
        ex.set_order("found", status="LIVE", matched=30, size=100, price=0.5)
        r = sync_live(db)
        assert r.orders[0]["exchange_order_id"] == "found"
        assert r.orders[0]["status"] == "partially_filled"
        assert get_open_positions(db, False)[0]["shares"] == 30
        assert unresolved_orders(db, "live") == []

    def test_no_trace_after_the_grace_period_is_rejected(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, **{"raise": TransportError("read timed out")})
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError):
            live_buy(db)
        assert sync_live(db).orders[0]["status"] == "unknown"  # within grace
        set_bot_setting("orders.unknown_grace_seconds", -1)
        monkeypatch.setattr(reconcile_mod, "MISS_GAP_SECONDS", 0)
        assert sync_live(db).orders[0]["status"] == "unknown"  # one reading
        assert sync_live(db).orders[0]["status"] == "rejected"
        assert unresolved_orders(db, "live") == []

    def test_two_candidates_stay_unknown(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, **{"raise": TransportError("read timed out")})
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError):
            live_buy(db)
        ex.trades = [taker_trade("a", 10, 0.5), taker_trade("b", 10, 0.5)]
        for oid in ("a", "b"):  # both look exactly like pmbot's intent
            ex.set_order(oid, status="MATCHED", matched=100, size=100, price=0.5)
        r = sync_live(db)
        assert r.orders[0]["status"] == "unknown" and "ambiguous" in r.orders[0]["note"]
        assert not r.healthy

    def test_an_order_placed_elsewhere_is_not_taken_for_it(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, **{"raise": TransportError("read timed out")})
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError):
            live_buy(db)  # 100 @ 0.50
        # The user then places 20 @ 0.50 on the same token in the web UI.
        ex.open = [NS(id="ui", asset_id="yes-asset")]
        ex.set_order("ui", status="LIVE", matched=0, size=20, price=0.5)
        set_bot_setting("orders.unknown_grace_seconds", -1)
        monkeypatch.setattr(reconcile_mod, "MISS_GAP_SECONDS", 0)
        sync_live(db)
        r = sync_live(db)
        assert r.orders[0]["status"] == "rejected"
        assert r.orders[0]["exchange_order_id"] is None

    def test_a_maker_only_fill_is_found(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, **{"raise": TransportError("read timed out")})
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError):
            live_buy(db)
        # It rested and was filled completely by someone else's taker order:
        # no open order, no taker leg — only a maker leg of this wallet.
        ex.trades = [
            maker_trade("rested", 100, 0.5),
            maker_trade("not-mine", 100, 0.5, maker="0xother"),
        ]
        ex.set_order("rested", status="MATCHED", matched=100, size=100, price=0.5)
        ex.set_order("not-mine", status="MATCHED", matched=100, size=100, price=0.5)
        set_bot_setting("orders.unknown_grace_seconds", -1)
        r = sync_live(db)
        assert r.orders[0]["exchange_order_id"] == "rested"
        assert r.orders[0]["status"] == "filled"
        assert get_open_positions(db, False)[0]["shares"] == 100

    def test_a_4xx_rejection_is_final_not_unknown(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, **{"raise": RequestRejectedError("bad", status=400)})
        db = create_db(":memory:")
        with pytest.raises(OrderRejectedError) as e:
            live_buy(db)
        assert not isinstance(e.value, OrderUnknownError)
        assert unresolved_orders(db, "live") == []
        types = [r[0] for r in db.execute("SELECT type FROM audit_log").fetchall()]
        assert "ORDER_REJECTED" in types


class TestTolerance:
    def test_a_rounding_gap_is_not_a_new_fill(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The post reports 99.998 shares; the read-back says 100.
        post(monkeypatch, status="matched", making_amount="50", taking_amount="99.998")
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        db = create_db(":memory:")
        o = live_buy(db)
        assert len(fills_for(db, o.order_ref)) == 1
        assert o.order_status == "filled"
        types = [r[0] for r in db.execute("SELECT type FROM audit_log").fetchall()]
        assert "LEDGER_MISMATCH" not in types


class TestWallet:
    def test_resolved_positions_are_not_imported(self, ex: FakeExchange) -> None:
        ex.wallet = [
            NS(
                asset_id="dead",
                condition_id="c",
                slug="old-market",
                title="Old market",
                size=500.0,
                avg_price=0.8,
                redeemable=True,
            )
        ]
        r = sync_live(create_db(":memory:"))
        assert r.imported == [] and r.resolved == ["Old market"] and r.healthy

    def test_external_position_is_imported_and_its_sale_books_pnl(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        m = make_market()
        ex.markets["will-x-happen"] = m
        ex.wallet = [
            NS(
                asset_id="yes-asset",
                condition_id=m.condition_id,
                slug="will-x-happen",
                title="Will X happen?",
                size=50.0,
                avg_price=0.4,
            )
        ]
        db = create_db(":memory:")
        r = sync_live(db)
        assert r.imported and r.imported[0]["shares"] == 50
        pos = get_open_positions(db, False)[0]
        assert pos["origin"] == "wallet" and pos["avg_price"] == 0.4
        # A later sell books realized P&L against the wallet's cost basis.
        monkeypatch.setattr(
            exposure_mod,
            "live_sources",
            lambda: ([NS(asset_id="yes-asset", size=50.0, cost_basis=20.0)], []),
        )
        post(monkeypatch, status="matched", making_amount="50", taking_amount="25")
        ex.set_order("o1", status="MATCHED", matched=50, size=50, price=0.5)
        execute_order(db, req(paper=False, action="sell", shares=50, limit_price=0.5))
        assert realized_pnl_today(db, False) == pytest.approx(50 * (0.5 - 0.4))
        # Imported once: the wallet no longer holds it, the ledger closed it.
        ex.wallet = []
        assert sync_live(db).imported == []

    def test_differences_are_reported_not_fixed(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, status="matched", making_amount="50", taking_amount="100")
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        db = create_db(":memory:")
        live_buy(db)
        ex.wallet = [
            NS(
                asset_id="yes-asset",
                condition_id="c",
                slug="will-x-happen",
                title="Will X happen?",
                size=60.0,
                avg_price=0.5,
            )
        ]
        # Bought just now: the wallet may lag, so the gap is pending, not a mismatch.
        r = sync_live(db)
        assert r.mismatches == [] and r.healthy
        assert any("ledger 100 shares, wallet 60" in m for m in r.pending)
        # Past the wallet-index lag the same gap is a mismatch of that token.
        db.execute("UPDATE trades SET timestamp = timestamp - 3600")
        db.execute("UPDATE positions SET opened_at = opened_at - 3600")
        r = sync_live(db)
        assert any("ledger 100 shares, wallet 60" in m for m in r.mismatches)
        assert list(r.mismatch_assets) == ["yes-asset"] and not r.healthy
        assert get_open_positions(db, False)[0]["shares"] == 100
        payload = db.execute(
            "SELECT payload FROM audit_log WHERE type='SYNC' ORDER BY id DESC"
        ).fetchone()[0]
        assert json.loads(payload)["mismatches"]


def test_paper_sync_has_nothing_to_do() -> None:
    from pmbot.cli.parse_args import parse_args
    from pmbot.commands.sync import handle_sync

    r = handle_sync(parse_args(["sync"]), create_db(":memory:"), True)
    assert r.data["mode"] == "paper"


def test_unknown_order_time_is_recorded() -> None:
    db = create_db(":memory:")
    ref = create_order(
        db,
        {
            "market_id": "501",
            "asset_id": "a",
            "side": "yes",
            "action": "buy",
            "order_type": "limit",
            "requested_shares": 1,
            "bound": 0.5,
            "mode": "live",
            "source": "cli",
        },
    )
    assert abs(get_order_row(db, ref)["created_at"] - now_sec()) <= 1


class TestConcurrentSync:
    """Two processes reconcile one order from two exchange snapshots (80, then
    100 shares matched). The ledger must end at 100, never 180."""

    def _two_processes(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> tuple[Any, Any, int]:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        path = str(tmp_path / "bot.db")
        a = create_db(path)
        ref = live_buy(a).order_ref
        return a, create_db(path), ref

    def test_the_other_sync_books_between_read_and_write(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        a, b, ref = self._two_processes(ex, monkeypatch, tmp_path)
        newer = FakeExchange()
        newer.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)

        class Older(FakeExchange):
            ran = False

            def account_trades(self, asset_id: str) -> list[Any]:
                # Process A has read 80 matched and is pricing its delta: process B
                # reconciles the newer snapshot to completion right now.
                if not Older.ran:
                    Older.ran = True
                    reconcile_mod.reconcile_order(b, ref, newer)  # type: ignore[arg-type]
                return []

        older = Older()
        older.set_order("o1", status="LIVE", matched=80, size=100, price=0.5)
        reconcile_mod.reconcile_order(a, ref, older)  # type: ignore[arg-type]
        assert get_order_row(a, ref)["filled_shares"] == pytest.approx(100)
        assert sum(f["shares"] for f in fills_for(a, ref)) == pytest.approx(100)
        assert get_open_positions(a, False)[0]["shares"] == pytest.approx(100)
        assert (
            get_order_row(a, ref)["status"] == "filled"
        )  # the older snapshot does not downgrade it

    def test_an_older_snapshot_after_a_newer_one_books_nothing(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        a, b, ref = self._two_processes(ex, monkeypatch, tmp_path)
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        reconcile_mod.reconcile_order(b, ref, ex)  # type: ignore[arg-type]
        ex.set_order("o1", status="LIVE", matched=80, size=100, price=0.5)
        reconcile_mod.reconcile_order(a, ref, ex)  # type: ignore[arg-type]
        assert get_order_row(a, ref)["filled_shares"] == pytest.approx(100)
        assert get_order_row(a, ref)["status"] == "filled"

    def test_a_final_status_still_applies_when_the_ledger_holds_more(
        self, ex: FakeExchange, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        db = create_db(":memory:")
        ref = live_buy(db).order_ref
        ex.set_order("o1", status="LIVE", matched=60, size=100, price=0.5)
        sync_live(db)
        ex.set_order("o1", status="CANCELED", matched=50, size=100, price=0.5)
        sync_live(db)
        row = get_order_row(db, ref)
        assert row["status"] == "cancelled" and row["filled_shares"] == pytest.approx(
            60
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM audit_log WHERE type = 'LEDGER_MISMATCH'"
            ).fetchone()[0]
            == 1
        )
