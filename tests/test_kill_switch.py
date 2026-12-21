"""Kill switch = stop new exposure: buys refused, sells (≤ held) and cancels allowed."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

import pmbot.risk.exposure as exposure_mod
from pmbot.cli.parse_args import ArgError, parse_args
from pmbot.commands import trade as trade_cmd
from pmbot.commands.trade import handle_cancel
from pmbot.db import create_db
from pmbot.db.repo import get_open_positions
from pmbot.trading import orders
from pmbot.trading.orders import OrderRejectedError, execute_order
from pmbot.utils.bot_config import set_bot_setting
from test_paper_depth import req

BIDS = [("0.48", "100000")]
ASKS = [("0.50", "100000")]


def test_kill_switch_refuses_buys_and_lets_paper_positions_wind_down(
    stub_book: Any,
) -> None:
    stub_book(BIDS, ASKS)
    db = create_db(":memory:")
    execute_order(db, req(shares=50, limit_price=0.5))
    set_bot_setting("mandate.kill_switch", True)
    with pytest.raises(OrderRejectedError, match="Kill switch is ON"):
        execute_order(db, req(shares=10, limit_price=0.5))
    with pytest.raises(OrderRejectedError, match="cannot sell 60"):
        execute_order(db, req(shares=60, action="sell"))  # no more than held
    assert execute_order(db, req(shares=50, action="sell")).ok
    assert get_open_positions(db, True) == []


def test_kill_switch_live_sell_is_bounded_by_the_wallet(
    stub_book: Any, live_account: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_book(BIDS, ASKS)
    monkeypatch.setattr(
        exposure_mod,
        "live_sources",
        lambda: ([NS(asset_id="yes-asset", size=20.0, cost_basis=10.0)], []),
    )
    sent: list[Any] = []
    monkeypatch.setattr(
        orders,
        "place_limit_order",
        lambda **kw: sent.append(kw)
        or NS(
            order_id="s1",
            status="live",
            making_amount=None,
            taking_amount=None,
            error=None,
            raw=None,
        ),
    )
    set_bot_setting("mandate.kill_switch", True)
    db = create_db(":memory:")
    with pytest.raises(OrderRejectedError, match="cannot sell 30"):
        execute_order(db, req(paper=False, action="sell", shares=30, limit_price=0.5))
    assert execute_order(
        db, req(paper=False, action="sell", shares=20, limit_price=0.5)
    ).ok
    assert len(sent) == 1


def test_cancel_all(monkeypatch: pytest.MonkeyPatch) -> None:
    db = create_db(":memory:")
    monkeypatch.setattr(trade_cmd, "cancel_all_orders", lambda: ["a", "b"])
    r = handle_cancel(parse_args(["cancel", "--all"]), db, False)
    assert r.data["canceled"] == ["a", "b"]
    n = db.execute("SELECT COUNT(*) FROM audit_log WHERE type='CANCEL_ALL'")
    assert n.fetchone()[0] == 1
    monkeypatch.delenv("POLYMARKET_PRIVATE_KEY", raising=False)
    paper = handle_cancel(parse_args(["cancel", "--all"]), db, True)
    assert paper.data["canceled"] == []


def test_cancel_all_reaches_the_exchange_when_paper_is_only_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live is opt-in, so a bare `cancel --all` after `kill` runs in paper mode
    by default. With a wallet configured it must still cancel the live orders;
    only an explicit --paper skips the exchange."""
    db = create_db(":memory:")
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0x" + "ab" * 32)
    monkeypatch.setattr(trade_cmd, "cancel_all_orders", lambda: ["a"])
    r = handle_cancel(parse_args(["cancel", "--all"]), db, True)
    assert r.data["canceled"] == ["a"]
    explicit = handle_cancel(parse_args(["cancel", "--all", "--paper"]), db, True)
    assert explicit.data["canceled"] == []


def test_cancel_all_errors() -> None:
    db = create_db(":memory:")
    with pytest.raises(ArgError):
        handle_cancel(parse_args(["cancel", "x", "--all"]), db, False)
    with pytest.raises(ArgError):
        handle_cancel(parse_args(["cancel"]), db, False)
