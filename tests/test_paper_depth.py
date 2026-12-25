"""Paper fills walk the order book; sizing and paper execution agree."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market, move_home
from pmbot.db import create_db
from pmbot.db.repo import get_open_positions, recent_trades
from pmbot.polymarket.types import BookLevel
from pmbot.trading import orders
from pmbot.trading.execution import walk_buy
from pmbot.trading.ledger import fills_for, get_order_row
from pmbot.trading.liquidation import estimate_liquidation
from pmbot.trading.orders import OrderRequest, execute_order
from test_clob_kelly import ob
from test_history import Prov, analyze, output

ASKS = [("0.44", "10"), ("0.45", "20"), ("0.47", "50"), ("0.50", "200")]
BIDS = [("0.43", "10"), ("0.42", "20"), ("0.40", "50")]


def req(**over: Any) -> OrderRequest:
    base: dict[str, Any] = {
        "market": over.get("market") or make_market(),
        "side": "yes",
        "action": "buy",
        "shares": 20,
        "paper": True,
        "source": "cli",
    }
    base.update(over)
    return OrderRequest(**base)


def levels(pairs: list[tuple[str, str]]) -> list[BookLevel]:
    return [BookLevel(float(p), float(s)) for p, s in pairs]


class TestPaperBuy:
    def test_walks_the_asks_within_the_slippage_bound(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        # Bound = 0.44 + 2¢ = 0.46: the 0.47 and 0.50 levels are out of reach.
        o = execute_order(db, req(shares=100, slippage=0.02))
        assert o.status == "partial" and o.shares == 30
        assert o.price == pytest.approx((10 * 0.44 + 20 * 0.45) / 30, abs=1e-4)
        assert "30 of 100" in o.message
        pos = get_open_positions(db, True)[0]
        assert pos["shares"] == 30 and pos["avg_price"] == pytest.approx(o.price)
        # A trades row is executed quantity only: the 30 filled shares, not the 100 asked.
        t = recent_trades(db, 5, True)[0]
        assert t["status"] == "matched" and t["shares"] == 30
        assert o.order_status == "cancelled"  # paper never rests: remainder cancelled

    def test_limit_at_the_marginal_price_fills_everything_at_the_vwap(
        self, stub_book: Any
    ) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        o = execute_order(db, req(shares=100, limit_price=0.5))
        assert o.status == "matched" and o.shares == 100
        assert o.price == pytest.approx(
            walk_buy(levels(ASKS), 100).gross_vwap, abs=1e-4
        )
        assert o.price > 0.44  # not the best ask

    def test_small_order_fills_at_the_best_ask(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        o = execute_order(create_db(":memory:"), req(shares=5))
        assert o.status == "matched" and o.price == 0.44

    def test_limit_below_the_best_ask_does_not_fill(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        o = execute_order(db, req(limit_price=0.43))
        assert o.status == "unfilled" and get_open_positions(db, True) == []


class TestPaperSell:
    def test_matches_the_review_liquidation_estimate(self, stub_book: Any) -> None:
        stub_book(BIDS, [("0.30", "1000")])
        db = create_db(":memory:")
        execute_order(db, req(shares=60, limit_price=0.3))
        o = execute_order(db, req(action="sell", shares=60, limit_price=0.40))
        book = ob("yes-asset", [], levels(BIDS))
        est = estimate_liquidation(book, 60)
        assert o.status == "matched" and o.price == pytest.approx(
            est.gross_vwap, abs=1e-4
        )
        assert o.realized_pnl == pytest.approx(est.gross_proceeds - 60 * 0.3, abs=0.01)

    def test_partial_sell_keeps_the_rest(self, stub_book: Any) -> None:
        stub_book(BIDS, [("0.30", "1000")])
        db = create_db(":memory:")
        execute_order(db, req(shares=60, limit_price=0.3))
        # Bound = 0.43 − 2¢ = 0.41: only the 0.43 and 0.42 bids qualify.
        o = execute_order(db, req(action="sell", shares=60, slippage=0.02))
        assert o.status == "partial" and o.shares == 30
        assert get_open_positions(db, True)[0]["shares"] == 30


def test_live_orders_never_book_the_paper_simulation(
    stub_book: Any, monkeypatch: pytest.MonkeyPatch, live_account: Any
) -> None:
    """A live order records the simulated walk as its pre-trade estimate, but
    books only what the exchange reports: never the simulated fill."""
    stub_book(BIDS, ASKS)
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        orders,
        "place_market_order",
        lambda **kw: sent.append(kw)
        or NS(
            order_id="x",
            status="matched",
            making_amount=None,
            taking_amount=None,
            error=None,
            raw=None,
        ),
    )
    db = create_db(":memory:")
    o = execute_order(db, req(paper=False, shares=10))
    assert sent and sent[0]["price_limit"] == 0.46
    # "matched" without amounts, and the order cannot be read back: nothing is
    # booked at an estimated price or size — the order is left for `sync`.
    assert o.status == "matched" and o.shares == 0 and o.order_status == "unknown"
    assert get_open_positions(db, False) == [] and recent_trades(db, 5, False) == []
    assert fills_for(db, o.order_ref) == []
    est = json.loads(get_order_row(db, o.order_ref)["pretrade"])
    assert est["est_shares"] == 10 and est["est_vwap"] == 0.44  # recorded only


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


def test_mandate_cap_is_measured_at_the_limit_price() -> None:
    from pmbot.trading.execution import max_shares_within_notional

    lad = levels([("0.44", "100"), ("0.50", "1000")])
    # 200 shares need a 0.50 limit: 200 × 0.50 = $100. 210 would be $105.
    assert max_shares_within_notional(lad, 210, 100) == pytest.approx(200)
    # Within the first level the cap is 100 / 0.44 = 227 > 100, so all 100 fit there.
    assert max_shares_within_notional(lad, 100, 100) == pytest.approx(100)
    assert max_shares_within_notional(lad, 300, 30) == pytest.approx(30 / 0.44)


def test_analyze_recommendation_matches_the_paper_fill(
    home: Path, monkeypatch: pytest.MonkeyPatch, stub_book: Any
) -> None:
    import pmbot.research as research

    monkeypatch.setattr(
        research,
        "create_research_provider",
        lambda model=None: Prov(output(probability_yes=0.62)),
    )
    yes_asks = [("0.44", "50"), ("0.45", "80"), ("0.47", "5000")]
    no_asks = [("0.57", "5000")]
    db = create_db(":memory:")
    d = analyze(
        db,
        book_fetcher=lambda a: ob(a, levels(yes_asks if a == "yes-asset" else no_asks)),
    )
    k = d.kelly
    assert k is not None and k.shares > 0 and k.levels_used > 1
    # Execute the recommendation the way the analyze offer does, on the same book.
    stub_book([], yes_asks)
    o = execute_order(
        db, req(market=d.market, shares=k.shares, limit_price=k.limit_price)
    )
    assert o.status == "matched" and o.shares == k.shares
    assert o.price == pytest.approx(k.entry_price, abs=1e-4)
    # The fill price is rounded to 4 decimals before the notional: a cent of drift.
    assert o.notional == pytest.approx(k.dollars, abs=0.02)
