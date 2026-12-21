"""Paper vs live: each live order's paper estimate (the same book walk a paper
order would fill) against its real immediate and later fills. No paper trade is
ever created for a live order."""

from __future__ import annotations

from typing import Any

import pytest
from polymarket.errors import RequestRejectedError, TransportError

import pmbot.risk.exposure as exposure_mod
import pmbot.trading.reconcile as reconcile_mod
from conftest import make_market
from pmbot.commands.execution import render_execution
from pmbot.db import create_db
from pmbot.db.repo import recent_trades
from pmbot.eval.execution import execution_report
from pmbot.polymarket.types import FeeParams
from pmbot.trading.orders import OrderRejectedError, OrderUnknownError, execute_order
from pmbot.trading.reconcile import sync_live
from test_paper_depth import req
from test_reconcile import FakeExchange, maker_trade, post, taker_trade


@pytest.fixture
def ex(monkeypatch: pytest.MonkeyPatch, live_account: Any, stub_book: Any) -> Any:
    stub_book([("0.48", "100000")], [("0.50", "100000")])
    fake = FakeExchange()
    monkeypatch.setattr(reconcile_mod, "live_api", fake)
    monkeypatch.setattr(exposure_mod, "live_sources", lambda: ([], []))
    return fake


def live(db: Any, shares: float = 100, price: float = 0.5, **kw: Any) -> Any:
    return execute_order(db, req(paper=False, shares=shares, limit_price=price, **kw))


def age(db: Any, seconds: int) -> None:
    """Let time pass: everything booked so far happened `seconds` ago."""
    db.execute("UPDATE orders SET created_at = created_at - ?", (seconds,))
    db.execute("UPDATE fills SET timestamp = timestamp - ?", (seconds,))


def compare(db: Any) -> Any:
    r = execution_report(db, paper=False)
    return r, r.live_comparisons


class TestImmediate:
    def test_a_match_at_submission_as_the_book_promised(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, status="matched", making_amount="50", taking_amount="100")
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        db = create_db(":memory:")
        live(db)
        r, [c] = compare(db)
        assert (c.est_shares, c.imm_shares, c.later_shares) == (100, 100, 0)
        assert c.outcome == "as_estimated" and c.price_gap == pytest.approx(0)
        [g] = r.paper_vs_live
        assert g.as_estimated == 1 and g.immediate_ratio == pytest.approx(1)
        assert recent_trades(db, 10, True) == []  # no paper trade is created

    def test_less_now_and_the_rest_later_through_sync(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)  # accepted, then read back right away
        ex.set_order("o1", status="LIVE", matched=40, size=100, price=0.5)
        ex.trades = [taker_trade("o1", 40, 0.49)]
        db = create_db(":memory:")
        live(db)
        age(db, 3600)
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        ex.trades.append(taker_trade("o1", 60, 0.5))
        sync_live(db)
        _, [c] = compare(db)
        assert (c.est_shares, c.imm_shares, c.later_shares) == (100, 40, 60)
        assert c.outcome == "less" and c.share_gap == pytest.approx(-60)
        assert c.imm_vwap == pytest.approx(0.49)
        assert c.price_gap == pytest.approx(-0.01)  # better than estimated
        assert c.later_booked_after is not None and c.later_booked_after >= 3600

    def test_more_than_the_visible_book_held(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch, stub_book: Any
    ) -> None:
        stub_book([("0.48", "1000")], [("0.50", "10")])
        post(monkeypatch, status="matched", making_amount="50", taking_amount="100")
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        db = create_db(":memory:")
        live(db)
        _, [c] = compare(db)
        assert c.est_shares == 10 and c.imm_shares == 100 and c.outcome == "more"

    def test_a_resting_order_estimated_nothing_and_filled_later(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.45)
        db = create_db(":memory:")
        live(db, price=0.45)  # below the ask: rests
        age(db, 600)
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.45)
        ex.trades = [maker_trade("o1", 100, 0.45)]
        sync_live(db)
        _, [c] = compare(db)
        assert c.est_shares == 0 and c.imm_shares == 0 and c.outcome == "as_estimated"
        assert c.later_shares == 100 and c.price_gap is None


class TestFees:
    def test_a_maker_fill_pays_less_than_the_taker_estimate(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch)
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        ex.trades = [maker_trade("o1", 100, 0.5)]  # read back at once
        db = create_db(":memory:")
        live(db, market=make_market(fee=FeeParams(0.02)))
        _, [c] = compare(db)
        assert c.est_fee_per_share == pytest.approx(0.005)  # taker at 0.50
        assert c.imm_fee_per_share == 0  # maker on a taker-only market
        assert c.fee_gap == pytest.approx(-0.005)

    def test_unknown_fees_give_no_fee_gap(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post(monkeypatch, status="matched", making_amount="50", taking_amount="100")
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        db = create_db(":memory:")
        live(db, market=make_market(fee=None))
        _, [c] = compare(db)
        assert c.est_fee_per_share is None and c.fee_gap is None


class TestNotCompared:
    def test_unknown_rejected_and_pre_estimate_orders(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = create_db(":memory:")
        post(monkeypatch, **{"raise": TransportError("read timed out")})
        with pytest.raises(OrderUnknownError):
            live(db)
        r, rows = compare(db)
        assert rows == [] and r.paper_vs_live[0].unresolved == 1
        assert "unknown outcome" in render_execution(r)
        db.execute("UPDATE orders SET status = 'cancelled', pretrade = NULL")
        r, _ = compare(db)
        assert r.paper_vs_live[0].no_estimate == 1
        post(monkeypatch, **{"raise": RequestRejectedError("bad", status=400)})
        with pytest.raises(OrderRejectedError):
            live(db, shares=10)
        r, _ = compare(db)
        g = r.paper_vs_live[0]
        assert (g.orders, g.unresolved, g.no_estimate) == (0, 0, 1)  # rejected: skipped

    def test_paper_orders_have_no_comparison(self, stub_book: Any) -> None:
        stub_book([("0.48", "1000")], [("0.50", "1000")])
        db = create_db(":memory:")
        execute_order(db, req(shares=10, limit_price=0.5))
        r = execution_report(db)
        assert r.paper_vs_live == [] and "Paper vs live" not in render_execution(r)


def test_report_shows_the_section(ex: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    post(monkeypatch, status="matched", making_amount="50", taking_amount="100")
    ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
    db = create_db(":memory:")
    live(db)
    r = execution_report(db)
    text = render_execution(r)
    assert "Paper vs live" in text and "1 / 0 / 0" in text
    assert r.to_dict()["paper_vs_live"][0]["immediate_ratio"] == pytest.approx(1)
