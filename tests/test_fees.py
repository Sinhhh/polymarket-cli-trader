"""Fees: the adapter against hand-computed values, Gamma parsing, and fee-aware
accounting (estimated / unknown, net P&L, paper cash, migration)."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

import pmbot.risk.exposure as exposure_mod
import pmbot.trading.reconcile as reconcile_mod
from conftest import make_market
from pmbot.db import create_db
from pmbot.db.repo import (
    fees_paid_since,
    get_open_positions,
    realized_pnl_today,
    recent_trades,
)
from pmbot.db.schema import migrate
from pmbot.polymarket.normalize import fee_params
from pmbot.polymarket.types import NO_FEES, FeeParams
from pmbot.trading.bankroll import paper_balance
from pmbot.trading.fees import fee_total, fill_fee, match_fee
from pmbot.trading.ledger import fills_for, get_order_row
from pmbot.trading.orders import OrderRejectedError, execute_order
from pmbot.trading.reconcile import sync_live
from pmbot.utils.bot_config import set_bot_setting
from test_paper_depth import req
from test_reconcile import FakeExchange, maker_trade, post, taker_trade

FEES = FeeParams(rate=0.02, exponent=1.0, taker_only=True)


class TestMatchFee:
    @pytest.mark.parametrize(
        ("shares", "price", "expected"),
        [
            (100, 0.5, 0.5),  # 100 × 0.02 × 0.25
            (100, 0.1, 0.18),  # 100 × 0.02 × 0.09
            (100, 0.9, 0.18),  # symmetric around 0.50
            (250, 0.3, 1.05),  # 250 × 0.02 × 0.21
        ],
    )
    def test_formula(self, shares: float, price: float, expected: float) -> None:
        assert match_fee(FEES, shares=shares, price=price) == pytest.approx(expected)

    def test_exponent_applies_to_the_price_curve(self) -> None:
        sq = FeeParams(rate=0.02, exponent=2.0)
        assert match_fee(sq, shares=100, price=0.5) == pytest.approx(0.125)

    def test_rounded_to_five_decimals_per_match(self) -> None:
        tiny = FeeParams(rate=0.0001)
        assert match_fee(tiny, shares=0.52, price=0.5) == 0.00001  # 0.000013
        assert match_fee(tiny, shares=0.01, price=0.5) == 0.0  # 0.00000025

    def test_maker(self) -> None:
        assert match_fee(FEES, shares=100, price=0.5, role="maker") == 0.0
        charged = FeeParams(rate=0.02, taker_only=False)
        assert match_fee(charged, shares=100, price=0.5, role="maker") == 0.5

    def test_no_fee_cases(self) -> None:
        assert match_fee(NO_FEES, shares=100, price=0.5) == 0.0
        assert match_fee(FEES, shares=100, price=1.0) == 0.0
        assert match_fee(FEES, shares=0, price=0.5) == 0.0


class TestFillFee:
    def test_each_level_is_a_match(self) -> None:
        q = fill_fee(FEES, [(10, 0.44, "taker"), (20, 0.45, "taker")])
        # 10 × 0.02 × 0.2464 = 0.04928 ; 20 × 0.02 × 0.2475 = 0.099
        assert q.fee == pytest.approx(0.14828)
        assert q.source == "estimated" and q.detail["rate"] == 0.02

    def test_unknown_schedule_is_unknown_not_zero(self) -> None:
        q = fill_fee(None, [(10, 0.5, "taker")])
        assert q.fee is None and q.source == "unknown"

    def test_fee_total(self) -> None:
        est = {"fee": 0.1, "fee_source": "estimated"}
        unk = {"fee": None, "fee_source": "unknown"}
        assert fee_total([]) == (None, "none")
        assert fee_total([est, est]) == (pytest.approx(0.2), "estimated")
        assert fee_total([est, unk]) == (pytest.approx(0.1), "unknown")
        assert fee_total([unk]) == (None, "unknown")


class TestGammaParsing:
    def test_fees_disabled_is_a_known_zero(self) -> None:
        assert fee_params(NS(fees_enabled=False, fee_schedule=None)) == NO_FEES

    def test_schedule(self) -> None:
        sched = NS(rate="0.02", exponent=1, taker_only=True, rebate_rate="0.25")
        p = fee_params(NS(fees_enabled=True, fee_schedule=sched))
        assert p == FeeParams(
            rate=0.02, exponent=1.0, taker_only=True, rebate_rate=0.25
        )

    def test_missing_data_is_unknown(self) -> None:
        assert fee_params(NS(fees_enabled=True, fee_schedule=None)) is None
        assert fee_params(NS(fees_enabled=None, fee_schedule=None)) is None
        assert fee_params(None) is None

    def test_unknown_taker_only_charges_makers(self) -> None:
        sched = NS(rate=0.02, exponent=None, taker_only=None, rebate_rate=None)
        p = fee_params(NS(fees_enabled=None, fee_schedule=sched))
        assert p == FeeParams(rate=0.02, exponent=1.0, taker_only=False)


def paper_buy(db: Any, shares: float, market: Any, price: float = 0.5) -> Any:
    return execute_order(db, req(market=market, shares=shares, limit_price=price))


def paper_sell(db: Any, shares: float, market: Any, price: float = 0.5) -> Any:
    return execute_order(
        db, req(market=market, action="sell", shares=shares, limit_price=price)
    )


class TestPaperAccounting:
    def test_a_paper_buy_books_an_estimated_fee_per_level(self, stub_book: Any) -> None:
        stub_book([("0.40", "1000")], [("0.44", "10"), ("0.45", "1000")])
        db = create_db(":memory:")
        o = paper_buy(db, 30, make_market(fee=FEES), price=0.45)
        assert o.fee == pytest.approx(0.14828) and o.fee_source == "estimated"
        fill = fills_for(db, o.order_ref)[0]
        assert fill["fee_source"] == "estimated" and '"taker"' in fill["fee_detail"]
        assert recent_trades(db, 1, True)[0]["fee"] == pytest.approx(0.14828)
        assert get_open_positions(db, True)[0]["fees"] == pytest.approx(0.14828)

    def test_unknown_schedule_books_an_unknown_fee(self, stub_book: Any) -> None:
        stub_book([("0.48", "1000")], [("0.50", "1000")])
        db = create_db(":memory:")
        o = paper_buy(db, 10, make_market(fee=None))
        assert o.fee is None and o.fee_source == "unknown"
        assert fills_for(db, o.order_ref)[0]["fee"] is None
        pos = get_open_positions(db, True)[0]
        assert pos["fees"] == 0 and pos["fees_unknown"] == 1
        paid = fees_paid_since(db, 0, True)
        assert paid.unknown == 1 and paid.total == 0

    def test_round_trip_net_pnl_and_paper_cash(self, stub_book: Any) -> None:
        stub_book([("0.50", "1000")], [("0.50", "1000")])
        db = create_db(":memory:")
        m = make_market(fee=FEES)
        start_cash = paper_balance(db).cash
        paper_buy(db, 100, m)  # fee 0.5
        paper_sell(db, 100, m)  # fee 0.5, gross P&L 0
        assert realized_pnl_today(db, True, net=False) == pytest.approx(0.0)
        assert realized_pnl_today(db, True) == pytest.approx(-1.0)
        assert paper_balance(db).cash == pytest.approx(start_cash - 1.0)

    def test_the_daily_loss_cap_counts_fees(self, stub_book: Any) -> None:
        stub_book([("0.50", "100000")], [("0.50", "100000")])
        set_bot_setting("mandate.max_daily_loss", 1)
        db = create_db(":memory:")
        m = make_market(fee=FeeParams(rate=0.05))
        paper_buy(db, 100, m)  # fee 1.25: gross P&L is still 0
        with pytest.raises(OrderRejectedError, match="net of fees"):
            paper_buy(db, 10, m)


def test_migration_marks_earlier_rows_unknown() -> None:
    db = create_db(":memory:")
    db.execute(
        "INSERT INTO positions (market_id, asset_id, side, shares, avg_price, paper,"
        " status, opened_at) VALUES ('m', 'a', 'yes', 1, 0.5, 1, 'open', 0)"
    )
    for table, col in [
        ("positions", "fees"),
        ("positions", "fees_unknown"),
        ("fills", "fee_source"),
        ("fills", "fee_detail"),
        ("trades", "fee"),
        ("trades", "fee_source"),
        ("orders", "fee_schedule"),
    ]:
        db.execute(f"ALTER TABLE {table} DROP COLUMN {col}")  # back to v3
    db.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
    migrate(db)
    migrate(db)  # idempotent
    pos = db.execute("SELECT fees, fees_unknown FROM positions").fetchone()
    assert tuple(pos) == (0, 1)
    cols = {r[1] for r in db.execute("PRAGMA table_info(fills)")}
    assert {"fee_source", "fee_detail"} <= cols


class TestReconcileFees:
    """Fees of fills that `sync` books from the exchange's trades."""

    @pytest.fixture
    def ex(
        self, monkeypatch: pytest.MonkeyPatch, live_account: Any, stub_book: Any
    ) -> Any:
        stub_book([("0.48", "100000")], [("0.50", "100000")])
        fake = FakeExchange()
        monkeypatch.setattr(reconcile_mod, "live_api", fake)
        monkeypatch.setattr(exposure_mod, "live_sources", lambda: ([], []))
        return fake

    def resting(self, ex: Any, monkeypatch: pytest.MonkeyPatch, fee: Any) -> Any:
        post(monkeypatch)
        ex.set_order("o1", status="LIVE", matched=0, size=100, price=0.5)
        db = create_db(":memory:")
        o = execute_order(
            db,
            req(market=make_market(fee=fee), paper=False, shares=100, limit_price=0.5),
        )
        return db, o

    def test_a_taker_leg(self, ex: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        db, o = self.resting(ex, monkeypatch, FEES)
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        ex.trades = [taker_trade("o1", 100, 0.4)]
        sync_live(db)
        fill = fills_for(db, o.order_ref)[0]
        assert fill["fee"] == pytest.approx(0.48)  # 100 × 0.02 × 0.24
        assert fill["fee_source"] == "estimated" and '"taker"' in fill["fee_detail"]
        assert get_open_positions(db, False)[0]["fees"] == pytest.approx(0.48)

    def test_a_maker_leg_on_a_taker_only_market_is_free(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, o = self.resting(ex, monkeypatch, FEES)
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        ex.trades = [maker_trade("o1", 100, 0.5)]
        sync_live(db)
        fill = fills_for(db, o.order_ref)[0]
        assert fill["fee"] == 0 and fill["fee_source"] == "estimated"
        assert '"maker"' in fill["fee_detail"]

    def test_no_trades_assumes_taker_at_the_limit(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, o = self.resting(ex, monkeypatch, FEES)
        ex.set_order("o1", status="CANCELED", matched=40, size=100, price=0.5)
        sync_live(db)
        fill = fills_for(db, o.order_ref)[0]
        assert fill["fee"] == pytest.approx(0.2)  # 40 × 0.02 × 0.25
        assert '"role_assumed": true' in fill["fee_detail"]

    def test_an_order_without_a_schedule_is_unknown(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, o = self.resting(ex, monkeypatch, None)  # like a pre-v4 order
        assert get_order_row(db, o.order_ref)["fee_schedule"] is None
        ex.set_order("o1", status="MATCHED", matched=100, size=100, price=0.5)
        ex.trades = [taker_trade("o1", 100, 0.5)]
        sync_live(db)
        fill = fills_for(db, o.order_ref)[0]
        assert fill["fee"] is None and fill["fee_source"] == "unknown"
        assert get_open_positions(db, False)[0]["fees_unknown"] == 1
        assert fees_paid_since(db, 0, False).unknown == 1
