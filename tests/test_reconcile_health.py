"""A live BUY needs a recent, clean reconciliation; any BUY must fit in free cash."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

import pmbot.risk.exposure as exposure_mod
import pmbot.trading.reconcile as reconcile
from pmbot.db import create_db
from pmbot.trading import orders
from pmbot.trading.orders import OrderRejectedError, execute_order
from pmbot.trading.reconcile import SyncReport, live_buy_block_reason
from pmbot.utils.bot_config import set_bot_setting
from test_paper_depth import req

BIDS = [("0.48", "100000")]
ASKS = [("0.50", "100000")]


def fake_sync(
    calls: list[int], *, errors: list[str] | None = None, mismatch: str | None = None
) -> Any:
    def run(db: Any, api: Any = None) -> SyncReport:
        calls.append(1)
        r = SyncReport("live", errors=list(errors or []))
        if mismatch:
            r.mismatch(mismatch, f"{mismatch}: ledger 10 shares, wallet 5")
        reconcile._record_health(db, r)
        return r

    return run


def age_health(db: Any, seconds: int) -> None:
    h = reconcile.read_sync_health(db)
    assert h is not None
    db.execute(
        "UPDATE meta SET value = json_set(value, '$.at', ?) WHERE key = 'live_sync_health'",
        (h.at - seconds,),
    )


class TestBlockReason:
    def test_never_synced_without_auto_sync(self) -> None:
        set_bot_setting("orders.auto_sync", False)
        reason = live_buy_block_reason(create_db(":memory:"), "a")
        assert reason and "never been reconciled" in reason

    def test_auto_sync_runs_once_then_a_fresh_clean_sync_is_reused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[int] = []
        monkeypatch.setattr(reconcile, "sync_live", fake_sync(calls))
        db = create_db(":memory:")
        assert live_buy_block_reason(db, "a") is None
        assert live_buy_block_reason(db, "a") is None
        assert len(calls) == 1

    def test_a_stale_sync_is_refreshed_or_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[int] = []
        monkeypatch.setattr(reconcile, "sync_live", fake_sync(calls))
        db = create_db(":memory:")
        live_buy_block_reason(db, "a")
        age_health(db, 601)
        assert live_buy_block_reason(db, "a") is None  # re-synced
        assert len(calls) == 2
        age_health(db, 601)
        set_bot_setting("orders.auto_sync", False)
        reason = live_buy_block_reason(db, "a")
        assert reason and "old" in reason and "orders.max_sync_age_seconds" in reason
        assert len(calls) == 2

    def test_sync_errors_block_every_buy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[int] = []
        monkeypatch.setattr(
            reconcile, "sync_live", fake_sync(calls, errors=["wallet: timeout"])
        )
        reason = live_buy_block_reason(create_db(":memory:"), "a")
        assert reason and "could not read the exchange" in reason
        assert "wallet: timeout" in reason

    def test_a_failing_sync_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(db: Any, api: Any = None) -> Any:
            raise ConnectionError("down")

        monkeypatch.setattr(reconcile, "sync_live", boom)
        reason = live_buy_block_reason(create_db(":memory:"), "a")
        assert reason and "automatic `pmbot sync` failed" in reason

    def test_a_mismatch_blocks_only_that_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[int] = []
        monkeypatch.setattr(reconcile, "sync_live", fake_sync(calls, mismatch="bad"))
        db = create_db(":memory:")
        reason = live_buy_block_reason(db, "bad")
        assert reason and "disagree on this token" in reason
        assert live_buy_block_reason(db, "other") is None

    def test_unreadable_health_counts_as_never_synced(self) -> None:
        set_bot_setting("orders.auto_sync", False)
        db = create_db(":memory:")
        db.execute(
            "INSERT INTO meta (key, value) VALUES ('live_sync_health', 'not json')"
        )
        reason = live_buy_block_reason(db, "a")
        assert reason and "never been reconciled" in reason


def test_sync_records_its_health() -> None:
    """The real sync_live records health even when it fails to read the exchange
    (the autouse fixture makes the exchange unreachable)."""
    db = create_db(":memory:")
    r = reconcile.sync_live(db)
    assert r.errors
    h = reconcile.read_sync_health(db)
    assert h is not None and h.errors == r.errors


class TestExecuteOrder:
    def test_an_unreconciled_live_buy_is_refused_and_audited(
        self, stub_book: Any, live_account: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_book(BIDS, ASKS)
        monkeypatch.setattr(
            reconcile, "live_buy_block_reason", lambda db, asset: "never synced"
        )
        db = create_db(":memory:")
        with pytest.raises(OrderRejectedError, match="not reconciled: never synced"):
            execute_order(db, req(paper=False, shares=10, limit_price=0.5))
        n = db.execute(
            "SELECT COUNT(*) FROM audit_log WHERE type='ORDER_BLOCKED'"
            " AND payload LIKE '%not reconciled%'"
        ).fetchone()[0]
        assert n == 1

    def test_a_live_sell_does_not_need_a_sync(
        self, stub_book: Any, live_account: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_book(BIDS, ASKS)
        monkeypatch.setattr(
            reconcile, "live_buy_block_reason", lambda db, asset: "never synced"
        )
        monkeypatch.setattr(
            exposure_mod,
            "live_sources",
            lambda: ([NS(asset_id="yes-asset", size=20.0, cost_basis=10.0)], []),
        )
        monkeypatch.setattr(
            orders,
            "place_limit_order",
            lambda **kw: NS(
                order_id="s1",
                status="live",
                making_amount=None,
                taking_amount=None,
                error=None,
                raw=None,
            ),
        )
        db = create_db(":memory:")
        assert execute_order(
            db, req(paper=False, action="sell", shares=20, limit_price=0.5)
        ).ok


class TestCash:
    def test_a_paper_buy_must_fit_in_paper_cash(self, stub_book: Any) -> None:
        stub_book(BIDS, ASKS)
        set_bot_setting("paper.bankroll", 100)
        set_bot_setting("mandate.max_notional_per_order", 1000)
        db = create_db(":memory:")
        with pytest.raises(OrderRejectedError, match="Insufficient paper cash"):
            execute_order(db, req(shares=300, limit_price=0.5))  # $150 > $100
        assert execute_order(db, req(shares=150, limit_price=0.5)).ok  # $75
        with pytest.raises(OrderRejectedError, match=r"\$25.00 is free"):
            execute_order(db, req(shares=60, limit_price=0.5))  # $30 > $25

    def test_live_cash_held_by_resting_buys_is_not_free(
        self, stub_book: Any, live_account: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_book(BIDS, ASKS)
        set_bot_setting("mandate.max_total_exposure", 5000)
        resting = NS(side="BUY", price=0.5, size=1900.0, filled=0.0)  # $950
        monkeypatch.setattr(exposure_mod, "live_sources", lambda: ([], [resting]))
        db = create_db(":memory:")
        with pytest.raises(
            OrderRejectedError, match=r"\$50.00 is free .*\$950.00 reserved"
        ):
            execute_order(db, req(paper=False, shares=200, limit_price=0.5))
