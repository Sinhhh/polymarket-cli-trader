"""Total exposure is capped at the order chokepoint, per account, on its source of truth."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

import pmbot.risk.exposure as exposure_mod
from pmbot.db import create_db, now_sec
from pmbot.db.repo import log_trade
from pmbot.trading import orders
from pmbot.trading.orders import OrderRejectedError, execute_order
from pmbot.utils.bot_config import set_bot_setting
from test_paper_depth import req

BIDS = [("0.48", "100000")]
ASKS = [("0.50", "100000")]


def pos(asset: str, size: float, cost: float, redeemable: bool = False) -> Any:
    return NS(asset_id=asset, size=size, cost_basis=cost, redeemable=redeemable)


def order(side: str, price: float, size: float, filled: float, asset: str = "a") -> Any:
    return NS(side=side, price=price, size=size, filled=filled, asset_id=asset)


@pytest.fixture
def live(
    monkeypatch: pytest.MonkeyPatch,
    live_account: Any,
    stub_book: Any,
) -> Any:
    """A live wallet whose positions/open orders the test sets; orders 'match' at the limit."""
    stub_book(BIDS, ASKS)
    state: dict[str, Any] = {"positions": [], "orders": []}
    monkeypatch.setattr(
        exposure_mod, "live_sources", lambda: (state["positions"], state["orders"])
    )
    placed: list[dict[str, Any]] = []

    def fill(**kw: Any) -> Any:
        placed.append(kw)
        return NS(
            order_id=f"o{len(placed)}",
            status="matched",
            making_amount=None,
            taking_amount=None,
            error=None,
            raw=None,
        )

    monkeypatch.setattr(orders, "place_limit_order", fill)
    state["placed"] = placed
    return state


class TestPaper:
    def test_split_orders_cannot_walk_past_the_cap(
        self,
        stub_book: Any,
    ) -> None:
        stub_book(BIDS, ASKS)
        set_bot_setting("mandate.max_total_exposure", 300)
        db = create_db(":memory:")
        for _ in range(3):  # 3 × $100 = $300: at the cap, allowed
            execute_order(db, req(shares=200, limit_price=0.5))
        with pytest.raises(OrderRejectedError, match="exceeds the cap of \\$300"):
            execute_order(db, req(shares=200, limit_price=0.5))
        n = db.execute("SELECT COUNT(*) FROM audit_log WHERE type='ORDER_BLOCKED'")
        assert n.fetchone()[0] == 1

    def test_paper_never_reads_the_live_account(
        self, stub_book: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_book(BIDS, ASKS)

        def boom() -> Any:
            raise AssertionError("paper read live exposure")

        monkeypatch.setattr(exposure_mod, "live_sources", boom)
        assert execute_order(create_db(":memory:"), req(shares=10)).ok

    def test_sells_are_not_capped(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        execute_order(db, req(shares=200, limit_price=0.5))
        set_bot_setting("mandate.max_total_exposure", 1)
        assert execute_order(db, req(shares=200, action="sell")).ok


class TestLive:
    def test_wallet_positions_and_open_buy_remainders_count(self, live: Any) -> None:
        set_bot_setting("mandate.max_total_exposure", 300)
        # $150 held (an external position too) + 60 unfilled of a BUY at 0.5 = $30;
        # its 40 filled shares are already in the wallet, so they are not added again.
        live["positions"] = [pos("x", 300, 100), pos("ext", 100, 50)]
        live["orders"] = [order("BUY", 0.5, 100, 40), order("SELL", 0.9, 50, 0)]
        db = create_db(":memory:")
        e = exposure_mod.live_exposure(db)
        assert e.total == pytest.approx(180)
        execute_order(db, req(paper=False, shares=200, limit_price=0.5))  # $100 → 280
        live["positions"].append(pos("yes-asset", 200, 100))
        with pytest.raises(OrderRejectedError, match="exceeds the cap"):
            execute_order(db, req(paper=False, shares=100, limit_price=0.5))

    def test_recent_fills_count_until_the_wallet_shows_them(self, live: Any) -> None:
        set_bot_setting("mandate.max_total_exposure", 150)
        db = create_db(":memory:")
        log_trade(
            db,
            {
                "timestamp": now_sec(),
                "market_id": "501",
                "asset_id": "yes-asset",
                "side": "yes",
                "action": "buy",
                "shares": 200,
                "price": 0.5,
                "notional": 100,
                "order_type": "limit",
                "status": "matched",
                "paper": 0,
            },
        )
        with pytest.raises(OrderRejectedError, match="exceeds the cap"):
            execute_order(db, req(paper=False, shares=200, limit_price=0.5))

    def test_unreadable_exchange_state_blocks_buys(
        self, live: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def down() -> Any:
            raise ConnectionError("data api down")

        monkeypatch.setattr(exposure_mod, "live_sources", down)
        db = create_db(":memory:")
        with pytest.raises(OrderRejectedError, match="new exposure is blocked"):
            execute_order(db, req(paper=False, shares=10, limit_price=0.5))
        assert live["placed"] == []

    def test_live_sell_cannot_exceed_held_minus_offered(self, live: Any) -> None:
        live["positions"] = [pos("yes-asset", 30, 15)]
        live["orders"] = [order("SELL", 0.6, 20, 5, asset="yes-asset")]
        db = create_db(":memory:")
        with pytest.raises(OrderRejectedError, match="cannot sell 20"):
            execute_order(
                db, req(paper=False, action="sell", shares=20, limit_price=0.5)
            )
        assert execute_order(
            db, req(paper=False, action="sell", shares=15, limit_price=0.5)
        ).ok

    def test_resolved_positions_hold_no_exposure(self, live: Any) -> None:
        set_bot_setting("mandate.max_total_exposure", 150)
        live["positions"] = [pos("lost", 1000, 400, redeemable=True)]
        db = create_db(":memory:")
        assert exposure_mod.live_exposure(db).total == 0
        assert execute_order(db, req(paper=False, shares=200, limit_price=0.5)).ok

    def test_a_sell_right_after_a_buy_is_not_refused_for_index_lag(
        self, live: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = create_db(":memory:")
        monkeypatch.setattr(
            orders,
            "place_limit_order",
            lambda **kw: NS(
                order_id=f"o-{kw['side']}",
                status="matched",
                making_amount="25" if kw["side"] == "buy" else "50",
                taking_amount="50" if kw["side"] == "buy" else "25",
                error=None,
                raw=None,
            ),
        )
        import pmbot.trading.reconcile as reconcile_mod

        monkeypatch.setattr(
            reconcile_mod,
            "live_api",
            NS(
                get_order=lambda oid: NS(
                    status="MATCHED", size_matched=50, original_size=50, price=0.5
                ),
                account_trades=lambda asset: [],
            ),
        )
        execute_order(db, req(paper=False, shares=50, limit_price=0.5))
        # The wallet (Data API) does not list the 50 shares yet.
        assert live["positions"] == []
        o = execute_order(
            db, req(paper=False, action="sell", shares=50, limit_price=0.5)
        )
        assert o.ok and o.shares == 50
