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


def test_kill_reports_what_is_already_sent() -> None:
    from pmbot.commands.misc import handle_mandate
    from pmbot.trading.ledger import create_order

    db = create_db(":memory:")
    for mode, action, status in (
        ("live", "buy", "open"),
        ("live", "buy", "unknown"),
        ("live", "sell", "open"),
        ("paper", "buy", "open"),
    ):
        create_order(
            db,
            {
                "mode": mode,
                "action": action,
                "status": status,
                "market_id": "1",
                "asset_id": "a",
                "side": "yes",
                "order_type": "limit",
                "requested_shares": 10,
                "limit_price": 0.5,
                "bound": 0.5,
                "source": "manual",
            },
        )
    res = handle_mandate(parse_args(["kill", "news"]), db)
    assert res.data["kill_switch"] is True and res.data["confirmed"] is True
    assert (res.data["resting_buys"], res.data["unknown_buys"]) == (1, 1)
    assert "sync" in res.human and "cancel --all" in res.human
    assert handle_mandate(parse_args(["resume"]), db).data["kill_switch"] is False


def test_kill_says_when_a_buy_may_still_complete(monkeypatch: Any) -> None:
    from pmbot.commands import misc
    from pmbot.risk import mandate

    monkeypatch.setattr(
        misc, "engage_kill_switch", lambda r: mandate.engage_kill_switch(r, wait=0)
    )
    with mandate.order_lock(1):
        res = misc.handle_mandate(parse_args(["kill"]), create_db(":memory:"))
    assert res.data["kill_switch"] is True and res.data["confirmed"] is False
    assert "not confirmed" in res.human and res.exit_code == 0


def test_the_old_setting_name_runs_kill_and_resume() -> None:
    from pmbot.commands.misc import handle_config
    from pmbot.risk.mandate import kill_switch_on

    db = create_db(":memory:")
    handle_config(parse_args(["config", "mandate.kill_switch", "true"]), db)
    assert kill_switch_on()
    handle_config(parse_args(["config", "mandate.kill_switch", "false"]), db)
    assert not kill_switch_on()


def test_kill_works_when_the_database_does_not(monkeypatch: Any, capsys: Any) -> None:
    from pmbot.cli import dispatch
    from pmbot.risk.mandate import kill_switch_on

    def broken() -> Any:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(dispatch, "get_db", broken)
    assert dispatch.dispatch(parse_args(["kill"])) == 1
    assert kill_switch_on()
    err = capsys.readouterr().err
    assert "Kill switch is ON" in err and "database is locked" in err


def test_a_kill_that_cannot_write_its_file_says_so(
    monkeypatch: Any, capsys: Any
) -> None:
    from pmbot.cli import dispatch

    def full(*a: Any) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(dispatch, "write_kill_file", full)
    assert dispatch.dispatch(parse_args(["kill"])) == 1
    err = capsys.readouterr().err
    assert "NOT on" in err and "No space left" in err
