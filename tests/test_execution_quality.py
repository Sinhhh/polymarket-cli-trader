"""Execution quality: the pre-trade estimate stored on each order, and the
slippage metrics measured against it. Metrics only — no decision reads them."""

from __future__ import annotations

import json
from typing import Any

import pytest

import pmbot.risk.exposure as exposure_mod
import pmbot.trading.reconcile as reconcile_mod
from conftest import make_market
from pmbot.cli.json_out import to_jsonable
from pmbot.commands.execution import render_execution
from pmbot.db import create_db
from pmbot.db.schema import migrate
from pmbot.eval.execution import execution_report
from pmbot.polymarket.types import FeeParams
from pmbot.trading.ledger import create_order, get_order_row, record_fill
from pmbot.trading.orders import execute_order
from pmbot.trading.reconcile import sync_live
from test_paper_depth import req
from test_reconcile import FakeExchange, post, taker_trade

ASKS = [("0.44", "10"), ("0.45", "20"), ("0.47", "50")]
BIDS = [("0.42", "10"), ("0.40", "50")]


def pretrade(db: Any, ref: int) -> dict[str, Any]:
    return json.loads(get_order_row(db, ref)["pretrade"])


class TestPretradeEstimate:
    def test_is_the_immediate_walk_on_the_same_book(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        o = execute_order(
            db,
            req(market=make_market(fee=FeeParams(0.02)), shares=30, limit_price=0.45),
        )
        est = pretrade(db, o.order_ref)
        assert est["best_ask"] == 0.44 and est["best_bid"] == 0.42
        assert est["mid"] == pytest.approx(0.43) and est["touch"] == 0.44
        assert est["bound"] == 0.45 and est["requested_shares"] == 30
        assert est["est_shares"] == 30 and est["est_levels"] == 2
        assert est["est_vwap"] == pytest.approx((10 * 0.44 + 20 * 0.45) / 30)
        assert (
            est["est_fee"] == pytest.approx(o.fee)
            and est["est_fee_source"] == "estimated"
        )
        assert o.price == pytest.approx(
            est["est_vwap"], abs=1e-4
        )  # paper = the estimate

    def test_a_limit_that_does_not_cross_estimates_nothing(
        self, stub_book: Any
    ) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        o = execute_order(db, req(limit_price=0.40))
        est = pretrade(db, o.order_ref)
        assert est["est_shares"] == 0 and est["est_vwap"] is None


class TestPaperSlippage:
    def test_costs_against_mid_touch_estimate_and_bound(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        execute_order(db, req(shares=30, limit_price=0.45))
        execute_order(db, req(limit_price=0.40))  # unfilled: lowers the fill rate
        r = execution_report(db, paper=True)
        [g] = r.groups
        vwap = (10 * 0.44 + 20 * 0.45) / 30
        assert (g.mode, g.source, g.orders, g.final_orders) == ("paper", "cli", 1, 2)
        assert g.means["vs_mid"] == pytest.approx(vwap - 0.43, abs=1e-4)
        assert g.means["vs_touch"] == pytest.approx(vwap - 0.44, abs=1e-4)
        assert g.means["vs_estimate"] == pytest.approx(
            0.0, abs=1e-4
        )  # price rounding only
        assert g.means["vs_bound"] == pytest.approx(vwap - 0.45, abs=1e-4)
        assert g.means["vs_bound"] <= 0
        assert g.fill_rate == pytest.approx(30 / 50)
        assert g.cost_vs_mid == pytest.approx(30 * (vwap - 0.43), abs=1e-2)

    def test_a_sell_is_signed_so_that_positive_is_worse(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        execute_order(db, req(shares=30, limit_price=0.45))
        execute_order(db, req(action="sell", shares=30, limit_price=0.40))
        sell = execution_report(db, paper=True).orders[-1]
        assert sell.action == "sell"
        assert sell.fill_vwap == pytest.approx((10 * 0.42 + 20 * 0.40) / 30, abs=1e-4)
        assert sell.vs_mid == pytest.approx(
            0.43 - sell.fill_vwap, abs=1e-6
        )  # received less
        assert sell.vs_touch > 0 and sell.vs_bound <= 0  # type: ignore[operator]


@pytest.fixture
def ex(monkeypatch: pytest.MonkeyPatch, live_account: Any, stub_book: Any) -> Any:
    stub_book([("0.48", "100000")], [("0.50", "100000")])
    fake = FakeExchange()
    monkeypatch.setattr(reconcile_mod, "live_api", fake)
    monkeypatch.setattr(exposure_mod, "live_sources", lambda: ([], []))
    return fake


class TestLiveSlippage:
    def test_fills_booked_by_sync_are_measured_against_the_estimate(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        db = create_db(":memory:")
        execute_order(db, req(paper=False, shares=100, limit_price=0.5))
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        ex.trades = [taker_trade("o1", 100, 0.49)]
        sync_live(db)
        [o] = execution_report(db, paper=False).orders
        assert o.est_vwap == 0.5 and o.fill_vwap == pytest.approx(0.49)
        assert o.vs_estimate == pytest.approx(-0.01)  # better than promised
        assert o.vs_mid == pytest.approx(0.0) and o.vs_bound == pytest.approx(-0.01)

    def test_a_fill_at_the_assumed_limit_has_no_price_metric(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        db = create_db(":memory:")
        execute_order(db, req(paper=False, shares=100, limit_price=0.5))
        ex.set_order("o1", status="CANCELED", matched=25, size=100, price=0.5)
        sync_live(db)  # no trade record: booked at the limit
        r = execution_report(db, paper=False)
        [g], [o] = r.groups, r.orders
        assert o.filled_shares == 25 and o.priced_shares == 0 and o.fill_vwap is None
        assert g.assumed_shares == 25 and all(v is None for v in g.means.values())
        assert g.fill_rate == pytest.approx(0.25)
        assert "left out of every price metric" in render_execution(r)


class TestReport:
    def test_an_order_from_before_v5_has_bound_and_fill_rate_only(self) -> None:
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
        record_fill(db, ref, fill_id="f1", shares=10, price=0.48, price_source="x")
        db.execute("UPDATE orders SET status = 'filled' WHERE id = ?", (ref,))
        r = execution_report(db)
        [g], [o] = r.groups, r.orders
        assert not o.has_estimate and g.no_estimate == 1
        assert o.vs_bound == pytest.approx(-0.02) and o.vs_mid is None
        assert g.means["vs_estimate"] is None and g.fill_rate == 1.0
        assert "before the pre-trade estimate" in render_execution(r)

    def test_modes_are_apart_and_the_window_applies(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        execute_order(db, req(shares=10, limit_price=0.45))
        o = execute_order(db, req(shares=10, limit_price=0.45))
        db.execute("UPDATE orders SET source = 'agent' WHERE id = ?", (o.order_ref,))
        r = execution_report(db)
        assert [(g.mode, g.source) for g in r.groups] == [
            ("paper", "agent"),
            ("paper", "cli"),
        ]
        assert execution_report(db, paper=False).groups == []
        db.execute("UPDATE orders SET created_at = created_at - 40 * 86400")
        assert execution_report(db, days=30).groups == []
        assert len(execution_report(db, days=60).orders) == 2

    def test_json_and_text(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        assert "No orders" in render_execution(execution_report(db))
        execute_order(db, req(shares=10, limit_price=0.45))
        r = execution_report(db)
        data = json.loads(json.dumps(to_jsonable(r)))
        assert data["groups"][0]["means"]["vs_estimate"] == pytest.approx(0, abs=1e-4)
        text = render_execution(r)
        assert "Execution quality" in text and "vs est." in text


def test_v5_migration_adds_the_estimate_column_once() -> None:
    db = create_db(":memory:")
    db.execute("ALTER TABLE orders DROP COLUMN pretrade")
    db.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")
    migrate(db)
    migrate(db)
    cols = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
    assert "pretrade" in cols
