from __future__ import annotations

import time
from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db
from pmbot.db.repo import apply_buy_fill, insert_risk_snapshot, log_trade
from pmbot.polymarket.types import NO_FEES
from pmbot.risk.gate import risk_gate
from pmbot.risk.kelly import implied_no_ask, kelly_core, kelly_for_market
from pmbot.risk.mandate import check_mandate
from pmbot.utils.bot_config import set_bot_setting

BASE: dict[str, Any] = {
    "bankroll": 1000,
    "multiplier": 0.5,
    "max_position_pct": 0.1,
    "min_edge": 0.05,
}


def fill(**over: Any) -> Any:
    f: dict[str, Any] = {
        "market_id": "m",
        "slug": None,
        "question": None,
        "category": "Politics",
        "event_id": "e",
        "asset_id": "a",
        "side": "yes",
        "shares": 10,
        "price": 0.5,
        "paper": False,
        "model_prob": None,
        "market_prob": None,
    }
    f.update(over)
    return f


class TestKellyCore:
    def test_yes_edge_priced_at_ask(self) -> None:
        r = kelly_core(fee=NO_FEES, **BASE, model_prob=0.7, yes_ask=0.55, no_ask=0.46)
        assert r.side == "yes"
        assert r.fraction == pytest.approx((0.7 - 0.55) / 0.45)
        # 0.333 * 0.5 * 1000 = 166 → capped at 10% = $100 → floor(100/0.55, 2dp)
        assert r.shares == 181.81
        assert r.dollars == pytest.approx(181.81 * 0.55, abs=0.01)

    def test_no_edge_uses_no_ask(self) -> None:
        r = kelly_core(fee=NO_FEES, **BASE, model_prob=0.2, yes_ask=0.42, no_ask=0.6)
        assert r.side == "no"
        assert r.executable_edge == pytest.approx(0.8 - 0.6)
        assert r.shares > 0

    def test_edge_below_threshold_not_sized(self) -> None:
        r = kelly_core(fee=NO_FEES, **BASE, model_prob=0.53, yes_ask=0.51, no_ask=0.51)
        assert r.shares == 0
        assert "below" in (r.skipped_reason or "")

    def test_size_below_market_minimum(self) -> None:
        r = kelly_core(
            fee=NO_FEES,
            **{**BASE, "bankroll": 10},
            model_prob=0.7,
            yes_ask=0.55,
            no_ask=0.46,
            min_order_size=5,
        )
        assert r.shares == 0
        assert "minimum" in (r.skipped_reason or "")

    def test_no_quotes_skips(self) -> None:
        assert kelly_core(
            fee=NO_FEES, **BASE, model_prob=0.9, yes_ask=None, no_ask=None
        ).skipped_reason

    def test_no_ask_implied_from_yes_bid(self) -> None:
        assert implied_no_ask(0.37) == 0.63

    def test_liquidity_haircut_on_thin_markets(self) -> None:
        thin = kelly_for_market(
            make_market(best_bid=0.4, best_ask=0.5, spread=0.1, volume_24h=100),
            0.8,
            1000,
        )
        assert thin.liquidity_adjusted


class TestRiskGate:
    def kelly(self) -> Any:
        return kelly_core(
            fee=NO_FEES, **BASE, model_prob=0.7, yes_ask=0.51, no_ask=0.51
        )

    def test_passes_all_six(self) -> None:
        r = risk_gate(
            market=make_market(),
            kelly=self.kelly(),
            db=create_db(":memory:"),
            model_prob=0.7,
        )
        assert [c.name for c in r.checks] == [
            "kelly",
            "liquidity",
            "correlation",
            "concentration",
            "drawdown",
            "sanity",
        ]
        assert r.passed

    def test_sanity_blocks_implausible_edge(self) -> None:
        # The BTC case: market ~50% here, model claims 2% — a 48pp gap is a model error, not alpha.
        r = risk_gate(
            market=make_market(),
            kelly=self.kelly(),
            db=create_db(":memory:"),
            model_prob=0.02,
        )
        sanity = next(c for c in r.checks if c.name == "sanity")
        assert not r.passed and not sanity.passed and "model error" in sanity.reason

    def test_sanity_blocks_near_certain_market(self) -> None:
        m = make_market(best_bid=0.99, best_ask=0.999, spread=0.009)
        r = risk_gate(
            market=m, kelly=self.kelly(), db=create_db(":memory:"), model_prob=0.98
        )
        sanity = next(c for c in r.checks if c.name == "sanity")
        assert not sanity.passed and "near-certain" in sanity.reason

    def test_fails_liquidity_on_wide_spread(self) -> None:
        r = risk_gate(
            market=make_market(best_bid=0.3, best_ask=0.5),
            kelly=self.kelly(),
            db=create_db(":memory:"),
        )
        assert not r.passed
        assert not next(c for c in r.checks if c.name == "liquidity").passed

    def test_fails_correlation_when_category_full(self) -> None:
        db = create_db(":memory:")
        for i in range(3):
            apply_buy_fill(
                db, fill(market_id=f"m{i}", event_id=f"e{i}", asset_id=f"a{i}")
            )
        r = risk_gate(market=make_market(), kelly=self.kelly(), db=db)
        assert not next(c for c in r.checks if c.name == "correlation").passed

    def test_blocks_second_leg_of_neg_risk_event(self) -> None:
        db = create_db(":memory:")
        apply_buy_fill(
            db, fill(market_id="other", category="Sports", event_id="77", asset_id="z")
        )
        r = risk_gate(market=make_market(neg_risk=True), kelly=self.kelly(), db=db)
        assert not next(c for c in r.checks if c.name == "correlation").passed

    def test_fails_drawdown_beyond_limit(self) -> None:
        db = create_db(":memory:")
        insert_risk_snapshot(
            db,
            {
                "timestamp": 1,
                "drawdown_current": 0.5,
                "drawdown_max": 0.5,
                "circuit_breaker_on": 0,
                "mode": "live",
            },
        )
        r = risk_gate(market=make_market(), kelly=self.kelly(), db=db)
        assert not next(c for c in r.checks if c.name == "drawdown").passed


class TestMandate:
    def test_kill_switch_and_buy_caps(self) -> None:
        db = create_db(":memory:")
        set_bot_setting("mandate.kill_switch", True)
        # Kill switch: no new exposure, but sells (which only reduce it) go through.
        assert not check_mandate(
            db, action="buy", shares=1, price=0.5, paper=False
        ).allowed
        assert check_mandate(
            db, action="sell", shares=1, price=0.5, paper=False
        ).allowed
        set_bot_setting("mandate.kill_switch", False)
        assert not check_mandate(
            db, action="buy", shares=300, price=0.5, paper=False
        ).allowed
        assert check_mandate(
            db, action="buy", shares=100, price=0.5, paper=False
        ).allowed
        assert check_mandate(
            db, action="sell", shares=5000, price=0.5, paper=False
        ).allowed

    def test_daily_realized_loss_cap(self) -> None:
        db = create_db(":memory:")
        log_trade(
            db,
            {
                "timestamp": int(time.time()),
                "market_id": "m",
                "asset_id": "a",
                "side": "yes",
                "action": "sell",
                "shares": 100,
                "price": 0.1,
                "notional": 10,
                "order_type": "market",
                "status": "matched",
                "paper": 0,
                "realized_pnl": -60,
            },
        )
        assert not check_mandate(
            db, action="buy", shares=10, price=0.5, paper=False
        ).allowed
        assert check_mandate(db, action="buy", shares=10, price=0.5, paper=True).allowed


class TestDriverConflict:
    def test_flags_probability_against_its_own_drivers(self) -> None:
        from pmbot.research.edge import driver_conflict, driver_lean
        from pmbot.research.types import Driver

        yes = [
            Driver(claim="a", direction="yes", impact="high"),
            Driver(claim="b", direction="yes", impact="moderate"),
        ]
        assert driver_lean(yes) == 1
        assert driver_conflict(0.1, yes) is not None
        assert driver_conflict(0.8, yes) is None
        mixed = [
            Driver(claim="a", direction="yes", impact="high"),
            Driver(claim="b", direction="no", impact="high"),
        ]
        assert driver_conflict(0.1, mixed) is None
        assert driver_conflict(0.5, []) is None
