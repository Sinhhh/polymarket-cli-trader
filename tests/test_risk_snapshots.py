"""Risk snapshots belong to one account (paper or live) and must be fresh to approve a BUY."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from conftest import fresh_live_snapshot
from pmbot.db import create_db, now_sec
from pmbot.db.repo import get_latest_snapshot
from pmbot.db.schema import migrate
from pmbot.polymarket.types import PmBalance
from pmbot.risk.circuit_breaker import check_circuit_breaker, take_snapshot
from pmbot.trading.bankroll import get_bankroll
from pmbot.trading.orders import OrderRejectedError, execute_order
from test_paper_depth import ASKS, BIDS, req


def bal(value: float) -> PmBalance:
    return PmBalance(
        cash=value,
        positions_value=0.0,
        open_exposure=0.0,
        portfolio_value=value,
        open_positions=0,
    )


def test_paper_and_live_breakers_read_only_their_own_snapshot() -> None:
    db = create_db(":memory:")
    fresh_live_snapshot(db, drawdown_current=0.9, daily_pnl=-5000)
    take_snapshot(db, bal(1000), "paper")
    assert check_circuit_breaker(db, "live").active
    assert not check_circuit_breaker(db, "paper").active
    assert get_latest_snapshot(db, "paper")["mode"] == "paper"
    assert get_latest_snapshot(db, "live")["mode"] == "live"


def test_paper_drawdown_is_tracked_from_the_paper_high_water_mark() -> None:
    db = create_db(":memory:")
    fresh_live_snapshot(db, portfolio_value=100_000)  # must not raise paper's HWM
    take_snapshot(db, bal(1000), "paper")
    s = take_snapshot(db, bal(700), "paper")
    assert s["drawdown_current"] == pytest.approx(0.3)
    assert s["daily_pnl"] == pytest.approx(-300)
    assert check_circuit_breaker(db, "paper").active  # 30% >= default 20%


def test_paper_bankroll_writes_a_paper_snapshot() -> None:
    db = create_db(":memory:")
    get_bankroll(db, True)
    assert get_latest_snapshot(db, "paper") is not None
    assert get_latest_snapshot(db, "live") is None


def test_stale_or_missing_snapshot_never_approves_when_freshness_is_required() -> None:
    db = create_db(":memory:")
    assert check_circuit_breaker(db, "live", require_fresh=True).active
    fresh_live_snapshot(db, timestamp=now_sec() - 3600)
    cb = check_circuit_breaker(db, "live", require_fresh=True)
    assert cb.active and "stale" in (cb.reason or "")
    assert not check_circuit_breaker(db, "live").active  # display path: no TTL
    fresh_live_snapshot(db)
    assert not check_circuit_breaker(db, "live", require_fresh=True).active


def test_paper_buy_ignores_a_tripped_live_breaker(stub_book: Any) -> None:
    stub_book(BIDS, ASKS)
    db = create_db(":memory:")
    fresh_live_snapshot(db, drawdown_current=0.9)
    o = execute_order(db, req(shares=10))
    assert o.status == "matched"


def test_live_buy_without_a_wallet_fails_closed(stub_book: Any) -> None:
    stub_book(BIDS, ASKS)
    db = create_db(":memory:")
    fresh_live_snapshot(db)  # an old wallet's snapshot is not current account state
    with pytest.raises(OrderRejectedError, match="new exposure is blocked"):
        execute_order(db, req(paper=False, shares=10))


def test_v1_database_gains_a_mode_column_defaulting_to_live() -> None:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        """CREATE TABLE risk_snapshots (
          id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp INTEGER NOT NULL,
          cash_balance REAL, portfolio_value REAL, open_exposure REAL,
          available_bankroll REAL, daily_pnl REAL, drawdown_current REAL,
          drawdown_max REAL, positions_count INTEGER,
          circuit_breaker_on INTEGER NOT NULL DEFAULT 0);
        INSERT INTO risk_snapshots (timestamp, drawdown_current) VALUES (1, 0.5);"""
    )
    migrate(db)
    migrate(db)  # idempotent
    row = db.execute("SELECT mode FROM risk_snapshots").fetchone()
    assert row["mode"] == "live"


def test_changing_the_paper_bankroll_starts_a_new_paper_account() -> None:
    from pmbot.utils.bot_config import set_bot_setting

    db = create_db(":memory:")
    take_snapshot(db, bal(1000), "paper")
    set_bot_setting("paper.bankroll", 100)
    s = take_snapshot(db, bal(100), "paper")
    assert s["drawdown_current"] == 0 and s["daily_pnl"] == 0
    assert not check_circuit_breaker(db, "paper").active
    s = take_snapshot(db, bal(70), "paper")  # a real 30% loss in the new account
    assert s["drawdown_current"] == pytest.approx(0.3)
