"""After a paper fill the runtime reads the book once more, and only reports what
it finds (docs/roadmap/pre-p3-changes.md §4)."""

# ruff: noqa: F811 — pytest fixtures
from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.autonomy import fill_check
from pmbot.commands.execution import render_execution
from pmbot.eval.execution import execution_report
from pmbot.history import store
from pmbot.polymarket.normalize import normalize_book
from pmbot.utils.bot_config import set_bot_setting
from test_autonomy import (  # noqa: F401
    _exits,
    _review,
    _runtime_position,
    cycle,
    db,
    home,
    markets,
    mk,
    on,
    prov,
    runtime_positions,
)


def later_book(
    monkeypatch: pytest.MonkeyPatch, bids: list[Any], asks: list[Any]
) -> None:
    raw = NS(
        asset_id="yes-asset",
        timestamp=None,
        bids=[NS(price=p, size=s) for p, s in bids],
        asks=[NS(price=p, size=s) for p, s in asks],
    )
    monkeypatch.setattr(
        fill_check, "fetch_order_book", lambda asset_id: normalize_book(raw)
    )


def checks(db: Any) -> list[dict[str, Any]]:
    return [e["payload"] for e in store.events(db, store.FILL_CHECK)]


def outcome(db: Any) -> tuple[Any, ...]:
    """What trading left behind, apart from times."""
    return tuple(
        [tuple(r) for r in db.execute(sql)]
        for sql in (
            "SELECT id, status, filled_shares, bound FROM orders",
            "SELECT id, status, shares, avg_price FROM positions",
            "SELECT status FROM runs",
            "SELECT id, status, shares FROM autonomy_decisions",
        )
    )


def test_an_unchanged_book_can_still_fill_it_all(db: Any, monkeypatch: Any) -> None:
    p = _runtime_position(db, monkeypatch)
    (c,) = checks(db)
    assert c["order_ref"] == db.execute("SELECT id FROM orders").fetchone()[0]
    assert c["filled_shares"] == c["still_fillable"] == p["shares"]
    assert c["vwap"] == pytest.approx(0.52) and c["fill_price"] == pytest.approx(0.52)
    assert (c["best_bid"], c["best_ask"], c["error"]) == (0.48, 0.52, None)
    assert "seconds" in c and "book_at" in c


def test_no_sooner_than_five_seconds_after_the_fill(db: Any, monkeypatch: Any) -> None:
    slept: list[float] = []
    monkeypatch.setattr(fill_check, "sleep", slept.append)
    _runtime_position(db, monkeypatch)
    assert len(slept) == 1 and 4 < slept[0] <= fill_check.MIN_SECONDS == 5


def test_a_thinner_book_fills_less(db: Any, monkeypatch: Any) -> None:
    later_book(monkeypatch, [("0.48", "9")], [("0.52", "3"), ("0.99", "9999")])
    _runtime_position(db, monkeypatch)
    (c,) = checks(db)
    assert c["still_fillable"] == 3 < c["filled_shares"]


def test_an_empty_book_fills_nothing(db: Any, monkeypatch: Any) -> None:
    later_book(monkeypatch, [], [])
    _runtime_position(db, monkeypatch)
    (c,) = checks(db)
    assert c["still_fillable"] == 0 and c["vwap"] is None and c["best_ask"] is None


def test_an_exit_is_checked_on_the_bids(db: Any, monkeypatch: Any) -> None:
    p = _runtime_position(db, monkeypatch)
    later_book(monkeypatch, [("0.48", "4")], [("0.52", "9999")])
    assert _exits(db, [_review(p, "EXIT")])["exits"] == 1
    c = checks(db)[-1]
    assert (c["action"], c["still_fillable"]) == ("sell", 4)
    assert runtime_positions(db) == []


def failing(asset_id: str) -> Any:
    raise ConnectionError("offline")


@pytest.mark.parametrize("bad", ["read", "event", "sleep"])
def test_a_failed_check_changes_nothing_else(
    bad: str, db: Any, monkeypatch: Any
) -> None:
    asked: list[str] = []

    def fail(*a: Any) -> Any:
        asked.append("x")
        raise ConnectionError("offline")

    name = {"read": "fetch_order_book", "event": "record_event", "sleep": "sleep"}[bad]
    monkeypatch.setattr(fill_check, name, fail)
    _runtime_position(db, monkeypatch)
    assert len(asked) == 1  # not repeated
    assert [r[0] for r in db.execute("SELECT status FROM runs")] == ["ok"]
    assert len(runtime_positions(db)) == 1
    if bad == "read":
        (c,) = checks(db)
        assert "offline" in c["error"] and c["still_fillable"] is None


def test_trading_is_the_same_with_and_without_the_check(
    db: Any, monkeypatch: Any
) -> None:
    from pmbot.autonomy import steps
    from pmbot.db import create_db

    def left(conn: Any) -> tuple[Any, ...]:
        on()
        markets(monkeypatch, make_market())
        cycle(conn)
        return outcome(conn)

    with_check = left(db)
    monkeypatch.setattr(steps, "check_fills", lambda *a: None)
    assert left(create_db(":memory:")) == with_check


def test_a_cycle_without_a_fill_reads_and_waits_for_nothing(
    db: Any, monkeypatch: Any
) -> None:
    monkeypatch.setattr(fill_check, "sleep", failing)
    monkeypatch.setattr(fill_check, "fetch_order_book", failing)
    on(autonomy__min_net_edge=0.5)
    markets(monkeypatch, make_market())
    cycle(db)
    assert checks(db) == [] and runtime_positions(db) == []


def test_nothing_is_checked_with_history_off(db: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(fill_check, "fetch_order_book", failing)
    set_bot_setting("history.enabled", False)
    _runtime_position(db, monkeypatch)
    assert checks(db) == []


def test_execution_shows_the_checked_fills(db: Any, monkeypatch: Any) -> None:
    on()
    markets(monkeypatch, mk(1), mk(2))
    books = [
        normalize_book(
            NS(
                asset_id="a",
                timestamp=None,
                bids=[],
                asks=[NS(price=price, size=size)],
            )
        )
        for price, size in (("0.51", "100000"), ("0.52", "1"))
    ]
    monkeypatch.setattr(fill_check, "fetch_order_book", lambda asset_id: books.pop(0))
    cycle(db)
    first, second = checks(db)
    r = execution_report(db, paper=True)
    f = r.fill_checks
    assert f is not None and (f.fills, f.failed) == (2, 0)
    filled = first["filled_shares"] + second["filled_shares"]
    assert f.still_fillable_share == pytest.approx(
        (first["still_fillable"] + 1) / filled, abs=1e-4
    )
    n = first["still_fillable"]
    assert f.price_gap == pytest.approx(-0.01 * n / (n + 1), abs=1e-4)
    text = render_execution(r)
    assert "Paper fills checked" in text and "2 fills" in text
    assert r.to_dict()["fill_checks"]["fills"] == 2
    live = execution_report(db, paper=False)
    assert live.fill_checks is None
