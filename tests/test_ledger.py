from __future__ import annotations

import time
from collections.abc import Iterator
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db, now_sec
from pmbot.db.repo import (
    apply_buy_fill,
    apply_sell_fill,
    get_open_positions,
    insert_edge,
    mark_edges_resolved,
    realized_pnl_today,
    recent_trades,
)
from pmbot.eval.backtest import run_backtest
from pmbot.eval.brier import Forecast, brier_score, wilson
from pmbot.eval.calibration import compute_calibration
from pmbot.eval.settle import resolved_yes
from pmbot.polymarket.public import set_public_client_for_tests
from pmbot.polymarket.types import PmOutcome
from pmbot.research import ttl_seconds_for_end_date
from pmbot.risk.mandate import check_mandate
from pmbot.trading.bankroll import paper_balance
from pmbot.trading.ledger import settle_position
from pmbot.trading.orders import OrderRejectedError, OrderRequest, execute_order
from pmbot.utils.bot_config import set_bot_setting


def fill(**over: Any) -> Any:
    f: dict[str, Any] = {
        "market_id": "m1",
        "slug": "s",
        "question": "Q?",
        "category": "Crypto",
        "event_id": "e1",
        "asset_id": "a1",
        "side": "yes",
        "shares": 100,
        "price": 0.4,
        "paper": True,
        "model_prob": 0.6,
        "market_prob": 0.4,
    }
    f.update(over)
    return f


class TestPositions:
    def test_average_partial_sell_settle(self) -> None:
        db = create_db(":memory:")
        apply_buy_fill(db, fill())
        apply_buy_fill(db, fill(shares=100, price=0.6))
        [p] = get_open_positions(db, True)
        assert p["shares"] == 200
        assert p["avg_price"] == pytest.approx(0.5)
        assert apply_sell_fill(db, "m1", "yes", 50, 0.7, True) == pytest.approx(10)
        assert settle_position(db, p["id"], True).pnl == pytest.approx(150 * 0.5 + 10)
        assert get_open_positions(db, True) == []

    def test_paper_balance_tracks_exposure(self) -> None:
        db = create_db(":memory:")
        set_bot_setting("paper.bankroll", 1000)
        apply_buy_fill(db, fill())
        b = paper_balance(db)
        assert b.cash == pytest.approx(960)
        assert b.open_exposure == pytest.approx(40)


@pytest.fixture
def stub_book() -> Iterator[Any]:
    def install(bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> None:
        book = NS(
            asset_id="yes-asset",
            timestamp=None,
            bids=[NS(price=p, size=s) for p, s in bids],
            asks=[NS(price=p, size=s) for p, s in asks],
        )
        set_public_client_for_tests(NS(get_order_book=lambda **_: book))

    yield install
    set_public_client_for_tests(None)


def req(**over: Any) -> OrderRequest:
    base: dict[str, Any] = {
        "market": make_market(),
        "side": "yes",
        "action": "buy",
        "shares": 20,
        "paper": True,
        "source": "cli",
    }
    base.update(over)
    return OrderRequest(**base)


class TestOrderChokepoint:
    def test_marketable_paper_buy_fills_at_best_ask(self, stub_book: Any) -> None:
        stub_book([("0.48", "100")], [("0.55", "50"), ("0.52", "100")])
        db = create_db(":memory:")
        o = execute_order(db, req())
        assert o.status == "matched"
        assert o.price == 0.52
        assert get_open_positions(db, True)[0]["shares"] == 20
        assert len(recent_trades(db, 5, True)) == 1

    def test_non_crossing_limit_rests_unfilled(self, stub_book: Any) -> None:
        stub_book([("0.48", "100")], [("0.52", "100")])
        db = create_db(":memory:")
        o = execute_order(db, req(limit_price=0.45))
        assert o.status == "unfilled"
        assert get_open_positions(db, True) == []

    def test_mandate_and_validation_block(self, stub_book: Any) -> None:
        stub_book([("0.48", "100")], [("0.52", "100")])
        db = create_db(":memory:")
        set_bot_setting("mandate.kill_switch", True)
        with pytest.raises(OrderRejectedError):
            execute_order(db, req(shares=10, source="agent"))
        set_bot_setting("mandate.kill_switch", False)
        with pytest.raises(OrderRejectedError, match="tick"):
            execute_order(db, req(shares=10, limit_price=0.455))
        with pytest.raises(OrderRejectedError, match="not accepting"):
            execute_order(db, req(shares=10, market=make_market(closed=True)))
        with pytest.raises(OrderRejectedError, match="Minimum"):
            execute_order(db, req(shares=2))

    def test_paper_sell_limited_to_held_shares(self, stub_book: Any) -> None:
        stub_book([("0.48", "100")], [("0.52", "100")])
        db = create_db(":memory:")
        with pytest.raises(OrderRejectedError, match="holds 0"):
            execute_order(db, req(action="sell", shares=5))
        execute_order(db, req(shares=20))
        with pytest.raises(OrderRejectedError, match="cannot sell 25"):
            execute_order(db, req(action="sell", shares=25))
        o = execute_order(db, req(action="sell", shares=20))
        assert o.status == "matched"
        assert o.realized_pnl == pytest.approx(20 * (0.48 - 0.52))
        assert get_open_positions(db, True) == []


class TestRealizedPnlToday:
    def test_partial_sell_then_settle_counts_once(self, stub_book: Any) -> None:
        """Partial sell +$10, settle the rest +$75: today's realized P&L is $85, not $95."""
        db = create_db(":memory:")
        stub_book([("0.50", "1000")], [("0.40", "1000")])
        execute_order(db, req(shares=200))  # 200 YES @ 0.40
        stub_book([("0.45", "1000")], [("0.50", "1000")])
        sell = execute_order(db, req(action="sell", shares=200 - 125))  # +0.05 × 75
        assert sell.realized_pnl == pytest.approx(3.75)
        [p] = get_open_positions(db, True)
        settle_position(db, p["id"], True)  # 125 × (1 − 0.40) = +75
        assert realized_pnl_today(db, True) == pytest.approx(3.75 + 75)

    def test_daily_loss_limit_uses_single_count(self, stub_book: Any) -> None:
        db = create_db(":memory:")
        stub_book([("0.50", "1000")], [("0.50", "1000")])
        execute_order(db, req(shares=180))  # 180 YES @ 0.50
        stub_book([("0.30", "1000")], [("0.35", "1000")])
        execute_order(db, req(action="sell", shares=90))  # 90 × −0.20 = −$18
        [p] = get_open_positions(db, True)
        settle_position(db, p["id"], False)  # 90 × (0 − 0.50) = −$45
        assert realized_pnl_today(db, True) == pytest.approx(-63)
        # Limit $70: the true loss (−$63) is inside it; the old double count (−$81) was not.
        set_bot_setting("mandate.max_daily_loss", 70)
        assert check_mandate(db, action="buy", shares=1, price=0.5, paper=True).allowed


class TestEvaluation:
    def test_brier_and_wilson(self) -> None:
        assert brier_score([Forecast(1, 1), Forecast(0, 1)]) == 0.5
        ci = wilson(60, 100)
        assert ci is not None
        assert ci[0] > 0.5 and ci[1] < 0.7

    def test_resolution_detection(self) -> None:
        assert (
            resolved_yes(
                make_market(
                    closed=True,
                    yes=PmOutcome("Yes", "a", 1),
                    no=PmOutcome("No", "b", 0),
                )
            )
            is True
        )
        assert resolved_yes(make_market(closed=True)) is None
        assert resolved_yes(make_market()) is None

    def test_backtest_scores_first_edge_per_market(self) -> None:
        db = create_db(":memory:")
        t = now_sec() - 3600

        def e(mid: str, model: float, mkt: float, ts: int = t) -> None:
            insert_edge(
                db,
                {
                    "market_id": mid,
                    "slug": mid,
                    "question": mid,
                    "category": "X",
                    "end_date": None,
                    "timestamp": ts,
                    "model_prob": model,
                    "market_prob": mkt,
                    "edge": model - mkt,
                    "confidence": "high",
                    "report_id": None,
                },
            )

        e("a", 0.8, 0.5)
        e("a", 0.2, 0.5, t + 60)  # later re-mark ignored
        e("b", 0.3, 0.6)
        mark_edges_resolved(db, "a", True)
        mark_edges_resolved(db, "b", False)
        r = run_backtest(db, days=1, min_edge=0.05, min_price=0.05, max_price=0.95)
        assert r.resolved == 2
        assert r.hit_rate == 1
        assert r.flat_bet_pnl == pytest.approx(0.5 + 0.6)
        assert r.skill is not None and r.skill > 0

    def test_calibration_from_settled_positions(self) -> None:
        db = create_db(":memory:")
        p = apply_buy_fill(db, fill(side="no", model_prob=0.3, market_prob=0.5))
        settle_position(db, p["id"], True)  # NO won → YES outcome 0
        cal = compute_calibration(db, True)
        assert cal.n == 1
        assert cal.brier_model == pytest.approx(0.09)
        assert cal.brier_market == pytest.approx(0.25)

    def test_research_ttl_shrinks_near_end(self) -> None:
        now = time.time()

        def iso(secs: float) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + secs))

        assert ttl_seconds_for_end_date(iso(3600), now) == 3600
        assert ttl_seconds_for_end_date(iso(3 * 86_400), now) == 6 * 3600
        assert ttl_seconds_for_end_date(None, now) == 24 * 3600
