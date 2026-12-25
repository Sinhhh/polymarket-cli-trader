"""Autonomous paper trading (roadmap v0.11 §11). Invariant 10 is asserted after
every test in this file that has a db (the `db` fixture's teardown)."""

from __future__ import annotations

import ast
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market, move_home
from pmbot.autonomy import steps as auto
from pmbot.autonomy.epochs import epoch_pnl, sync_epoch
from pmbot.autonomy.reconcile import Anomaly, position_fill_shares, reconcile
from pmbot.commands import run as run_mod
from pmbot.commands import scan
from pmbot.db import create_db, now_sec
from pmbot.db.repo import get_open_positions
from pmbot.polymarket import fresh
from pmbot.polymarket.public import MarketFetch
from pmbot.trading.ledger import create_order, record_fill
from pmbot.trading.orders import (
    CommitRefusedError,
    OrderRejectedError,
    commit_prepared,
    execute_order,
    prepare_order,
)
from pmbot.utils.bot_config import set_bot_setting
from test_history import Prov, analyze
from test_paper_depth import req

BIDS = [("0.48", "1000")]
ASKS = [("0.52", "100000")]


# --- fixtures ----------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


@pytest.fixture
def prov(monkeypatch: pytest.MonkeyPatch) -> Prov:
    import pmbot.research as research

    p = Prov()  # P(yes) = 0.6 against a 0.5 market
    monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
    return p


@pytest.fixture
def db(home: Path, prov: Prov, stub_book: Any) -> Any:
    stub_book(BIDS, ASKS)
    conn = create_db(":memory:")
    yield conn
    assert_consistent(conn)  # invariant 10, after every test that has a db


def assert_consistent(db: sqlite3.Connection) -> None:
    """Invariant 10 (§9): positions, orders and decisions agree with the fills."""
    for p in db.execute("SELECT * FROM positions WHERE paper = 1 AND status = 'open'"):
        assert abs(position_fill_shares(db, p) - p["shares"]) < 1e-6, dict(p)
    for o in db.execute(
        "SELECT o.id, o.filled_shares, COALESCE(SUM(f.shares), 0) s FROM orders o "
        "LEFT JOIN fills f ON f.order_ref = o.id WHERE o.mode = 'paper' GROUP BY o.id"
    ):
        assert abs(o["filled_shares"] - o["s"]) < 1e-6
    for d in db.execute(
        "SELECT d.status, o.status AS os, o.filled_shares, o.requested_shares FROM autonomy_decisions d "
        "JOIN orders o ON o.id = d.order_ref"
    ):
        assert d["os"] in ("filled", "cancelled")
        want = (
            "unfilled"
            if d["filled_shares"] <= 1e-9
            else ("filled" if d["os"] == "filled" else "partial")
        )
        assert d["status"] == want
    assert not db.execute(
        "SELECT 1 FROM autonomy_decisions WHERE status = 'pending'"
    ).fetchone()


def on(**settings: Any) -> None:
    set_bot_setting("autonomy.paper", True)
    for k, v in settings.items():
        set_bot_setting(k.replace("__", "."), v)


def markets(monkeypatch: pytest.MonkeyPatch, *ms: Any) -> None:
    """Serve these open markets to the scan, the review, settlements (none
    resolved) and the exits step, in place of Gamma."""
    import pmbot.commands.review as review_mod
    import pmbot.eval.settle as settle_mod

    def fetch(ids: list[str], *, closed: bool | None = None) -> MarketFetch:
        found = {} if closed else {m.id: m for m in ms if m.id in ids}
        return MarketFetch(markets=found, missing=[i for i in ids if i not in found])

    monkeypatch.setattr(scan, "list_top_markets", lambda **_: list(ms))
    monkeypatch.setattr(review_mod, "fetch_markets_by_ids", fetch)
    monkeypatch.setattr(settle_mod, "fetch_markets_by_ids", fetch)
    monkeypatch.setattr(fresh, "fetcher", lambda ids: fetch(ids))


def mk(i: int) -> Any:
    """A market of its own: id, slug, category and event."""
    return make_market(
        id=str(600 + i), slug=f"m{i}", category=f"c{i}", event_id=f"e{i}"
    )


def decisions(db: Any, **where: Any) -> list[dict[str, Any]]:
    sql = "SELECT * FROM autonomy_decisions"
    if where:
        sql += " WHERE " + " AND ".join(f"{k} = ?" for k in where)
    return [dict(r) for r in db.execute(sql + " ORDER BY id", tuple(where.values()))]


def runtime_positions(db: Any) -> list[dict[str, Any]]:
    return [p for p in get_open_positions(db, True) if p["source"] == "runtime"]


def steps_of(r: Any) -> list[str]:
    return [s.name for s in r.steps]


def cycle(db: Any) -> Any:
    return run_mod.run_cycle(db)


# --- behaviour -----------------------------------------------------------------------


def test_off_by_default_is_v010_plus_reconcile(db: Any, monkeypatch: Any) -> None:
    markets(monkeypatch, make_market())
    r = cycle(db)
    assert steps_of(r) == ["reconcile", "settlements", "review", "scan"]
    assert (
        decisions(db) == []
        and db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    )


def test_an_entry_is_placed_through_prepare_and_commit(
    db: Any, monkeypatch: Any
) -> None:
    on()
    markets(monkeypatch, make_market())
    r = cycle(db)
    assert steps_of(r) == [
        "reconcile",
        "settlements",
        "review",
        "exits",
        "scan",
        "entries",
    ]
    (d,) = decisions(db, kind="entry")
    assert d["status"] == "filled" and d["order_ref"] and d["epoch_id"] == 1
    assert d["decision_vwap"] == pytest.approx(0.52) and d["net_edge"] > 0.05
    (p,) = runtime_positions(db)
    assert p["epoch_id"] == 1 and p["shares"] == d["shares"]
    o = db.execute("SELECT * FROM orders WHERE id = ?", (d["order_ref"],)).fetchone()
    assert o["source"] == "runtime" and o["status"] == "filled"


def test_a_rerun_with_the_same_report_writes_nothing(db: Any, monkeypatch: Any) -> None:
    on()
    markets(monkeypatch, make_market())
    cycle(db)
    n = len(decisions(db)), db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    cycle(db)
    assert (
        len(decisions(db)),
        db.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
    ) == n


def test_the_entry_quotas_stop_entries_with_a_reason(db: Any, monkeypatch: Any) -> None:
    on(autonomy__max_entries_per_cycle=1)
    ms = [mk(i) for i in range(3)]
    markets(monkeypatch, *ms)
    cycle(db)
    ds = decisions(db, kind="entry")
    assert [d["status"] for d in ds].count("filled") == 1
    blocked = [d for d in ds if d["blocked"]]
    assert len(blocked) == 2 and all(
        "max_entries_per_cycle" in d["reason"] for d in blocked
    )
    # A blocked skip does not use up the report: next cycle it is considered again.
    set_bot_setting("autonomy.max_entries_per_cycle", 5)
    cycle(db)
    assert len(runtime_positions(db)) == 3


def test_the_day_and_open_quotas(db: Any, monkeypatch: Any) -> None:
    on(autonomy__max_open_positions=1)
    ms = [mk(i) for i in range(2)]
    markets(monkeypatch, *ms)
    cycle(db)
    assert len(runtime_positions(db)) == 1
    assert any("max_open_positions" in (d["reason"] or "") for d in decisions(db))
    db.execute("DELETE FROM autonomy_decisions WHERE blocked = 1")
    set_bot_setting("autonomy.max_open_positions", 10)
    set_bot_setting("autonomy.max_entries_per_day", 1)
    cycle(db)
    assert len(runtime_positions(db)) == 1
    assert any("max_entries_per_day" in (d["reason"] or "") for d in decisions(db))


def test_skipped_and_rejected_never_use_quota(db: Any) -> None:
    for status in ("skipped", "rejected", "unfilled", "abandoned"):
        auto.insert_decision(
            db, run_id=7, kind="entry", market_id=status, status=status
        )
    set_bot_setting("autonomy.max_entries_per_cycle", 1)
    assert auto.quota_problem(db, 7) is None
    auto.insert_decision(db, run_id=7, kind="entry", market_id="p", status="pending")
    assert "max_entries_per_cycle" in (auto.quota_problem(db, 7) or "")
    db.execute("DELETE FROM autonomy_decisions WHERE status = 'pending'")


def test_two_entries_cannot_take_the_last_slot(db: Any) -> None:
    on(autonomy__max_open_positions=1)
    auto.begin_cycle(1)
    m1, m2 = mk(1), mk(2)
    analyze(db, market=m1)
    analyze(db, market=m2)
    p1 = prepare_order(db, req(market=m1, source="runtime", shares=10))
    p2 = prepare_order(db, req(market=m2, source="runtime", shares=10))
    check = lambda d: auto.quota_problem(d, 1)  # noqa: E731
    commit_prepared(db, p1, recheck=check)
    with pytest.raises(CommitRefusedError, match="limits_changed"):
        commit_prepared(db, p2, recheck=check)
    assert len(runtime_positions(db)) == 1


def test_a_low_net_edge_is_skipped(db: Any, monkeypatch: Any) -> None:
    on(autonomy__min_net_edge=0.2)
    markets(monkeypatch, make_market())
    cycle(db)
    (d,) = decisions(db)
    assert d["status"] == "skipped" and "net edge" in d["reason"] and not d["blocked"]
    assert runtime_positions(db) == []


def test_a_refusal_at_prepare_is_a_rejected_decision(db: Any, monkeypatch: Any) -> None:
    import pmbot.trading.orders as orders

    on()
    markets(monkeypatch, make_market())
    real = orders.prepare_order
    monkeypatch.setattr(
        auto,
        "prepare_order",
        lambda d, r: real(d, replace(r, shares=r.shares * 50)),  # above the Kelly cap
    )
    r = cycle(db)
    (d,) = decisions(db)
    assert (
        d["status"] == "rejected"
        and "mandate cap" in d["reason"]
        and d["order_ref"] is None
    )
    assert [s for s in r.steps if s.name == "entries"][0].status == "ok"
    assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_manual_paper_buys_are_refused_while_autonomy_is_on(db: Any) -> None:
    execute_order(db, req(shares=10))  # a manual position, before autonomy
    on()
    with pytest.raises(OrderRejectedError, match="Manual paper BUYs are refused"):
        execute_order(db, req(shares=10))
    out = execute_order(db, req(action="sell", shares=10))
    assert out.shares == 10


# --- exits -------------------------------------------------------------------------


def _runtime_position(db: Any, monkeypatch: Any, m: Any = None) -> dict[str, Any]:
    on()
    markets(monkeypatch, m or make_market())
    cycle(db)
    (p,) = runtime_positions(db)
    return p


def _review(pos: dict[str, Any], action: str, vwap: float = 0.48) -> Any:
    return NS(
        position_id=pos["id"],
        action=action,
        gross_vwap=vwap,
        book_at=now_sec(),
        report_id=None,
    )


def _exits(db: Any, rows: list[Any], run_id: int = 99) -> dict[str, int]:
    ctx = auto.begin_cycle(run_id)
    ctx.reconcile = reconcile(db)
    ctx.review_rows = rows
    return auto.step_exits(db)


def test_exit_sells_the_current_shares_and_closes(db: Any, monkeypatch: Any) -> None:
    p = _runtime_position(db, monkeypatch)
    assert _exits(db, [_review(p, "EXIT")])["exits"] == 1
    assert runtime_positions(db) == []
    (d,) = decisions(db, kind="exit")
    assert (
        d["status"] == "filled" and d["shares"] == p["shares"] and d["review_key"] == 99
    )


def test_exit_on_a_manual_position_does_nothing(db: Any, monkeypatch: Any) -> None:
    execute_order(db, req(shares=10))
    (p,) = get_open_positions(db, True)
    on()
    markets(monkeypatch, make_market())
    assert _exits(db, [_review(p, "EXIT")]) == {"exits": 0, "rejected": 0, "skipped": 0}
    assert decisions(db) == [] and get_open_positions(db, True)


def test_reassess_is_recorded_and_not_traded(db: Any, monkeypatch: Any) -> None:
    p = _runtime_position(db, monkeypatch)
    _exits(db, [_review(p, "REASSESS")])
    (d,) = decisions(db, kind="exit")
    assert d["status"] == "skipped" and d["reason"] == "REASSESS"
    assert runtime_positions(db)


def test_one_exit_decision_per_verdict(db: Any, monkeypatch: Any) -> None:
    p = _runtime_position(db, monkeypatch)
    rows = [_review(p, "REASSESS")]
    _exits(db, rows)
    _exits(db, rows)  # the same review_key: nothing new
    assert len(decisions(db, kind="exit")) == 1
    with pytest.raises(sqlite3.IntegrityError):
        auto.insert_decision(
            db,
            run_id=99,
            kind="exit",
            market_id="x",
            position_id=p["id"],
            review_key=99,
            status="skipped",
        )


def test_a_pending_decision_blocks_that_positions_exit(
    db: Any, monkeypatch: Any
) -> None:
    p = _runtime_position(db, monkeypatch)
    auto.insert_decision(
        db,
        run_id=1,
        kind="exit",
        market_id=p["market_id"],
        position_id=p["id"],
        status="pending",
    )
    _exits(db, [_review(p, "EXIT")])
    assert runtime_positions(db)
    assert [d["reason"] for d in decisions(db, kind="exit", review_key=99)] == [
        "anomaly on this position"
    ]
    db.execute("DELETE FROM autonomy_decisions WHERE status = 'pending'")


def test_after_a_partial_exit_the_next_is_for_the_rest(
    db: Any, monkeypatch: Any, stub_book: Any
) -> None:
    p = _runtime_position(db, monkeypatch)
    stub_book([("0.48", str(p["shares"] / 2))], ASKS)
    _exits(db, [_review(p, "EXIT")], run_id=100)
    (d,) = decisions(db, kind="exit")
    assert d["status"] == "partial"
    (left,) = runtime_positions(db)
    stub_book(BIDS, ASKS)
    _exits(db, [_review(left, "EXIT")], run_id=101)
    d2 = decisions(db, kind="exit", review_key=101)[0]
    assert d2["shares"] == pytest.approx(left["shares"]) and d2["status"] == "filled"


def test_the_book_moved_guard_refuses_an_exit(db: Any, monkeypatch: Any) -> None:
    p = _runtime_position(db, monkeypatch)
    _exits(db, [_review(p, "EXIT", vwap=0.55)])  # walked 0.48 vs 0.55
    (d,) = decisions(db, kind="exit")
    assert d["status"] == "rejected" and "book moved" in d["reason"]


# --- sells (§6.3) ------------------------------------------------------------------


def test_kill_switch_blocks_runtime_buys_and_allows_sells(
    db: Any, monkeypatch: Any
) -> None:
    p = _runtime_position(db, monkeypatch)
    set_bot_setting("mandate.kill_switch", True)
    other = make_market(id="9", slug="z")
    markets(monkeypatch, make_market(), other)
    with pytest.raises(OrderRejectedError, match="Kill switch"):
        execute_order(db, req(source="runtime", shares=10, market=other))
    assert _exits(db, [_review(p, "EXIT")])["exits"] == 1


def test_a_sell_above_the_ledger_is_refused(db: Any, monkeypatch: Any) -> None:
    p = _runtime_position(db, monkeypatch)
    with pytest.raises(OrderRejectedError, match="cannot sell"):
        prepare_order(db, req(source="runtime", action="sell", shares=p["shares"] + 1))
    pr = prepare_order(db, req(source="runtime", action="sell", shares=p["shares"]))
    db.execute("UPDATE positions SET shares = shares - 1 WHERE id = ?", (p["id"],))
    with pytest.raises(CommitRefusedError, match="held_changed"):
        commit_prepared(db, pr)
    db.execute("UPDATE positions SET shares = shares + 1 WHERE id = ?", (p["id"],))


def test_a_db_error_reading_held_shares_refuses_the_sell(
    db: Any, monkeypatch: Any
) -> None:
    import pmbot.trading.orders as orders

    p = _runtime_position(db, monkeypatch)

    def broken(*a: Any, **k: Any) -> Any:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(orders, "find_open_position", broken)
    with pytest.raises(OrderRejectedError, match="Cannot read the paper ledger"):
        prepare_order(db, req(source="runtime", action="sell", shares=p["shares"]))


@pytest.mark.parametrize(
    ("bids", "asks", "match"),
    [([], ASKS, "No bids"), ([("0.6", "1000")], [("0.55", "10")], "crossed")],
)
def test_an_untrustworthy_bid_book_refuses_a_runtime_sell(
    db: Any, monkeypatch: Any, stub_book: Any, bids: Any, asks: Any, match: str
) -> None:
    p = _runtime_position(db, monkeypatch)
    stub_book(bids, asks)
    with pytest.raises(OrderRejectedError, match=match):
        prepare_order(db, req(source="runtime", action="sell", shares=p["shares"]))


def test_a_stale_book_refuses_a_runtime_sell(db: Any, monkeypatch: Any) -> None:
    import pmbot.trading.orders as orders

    p = _runtime_position(db, monkeypatch)
    real = orders.fetch_order_book
    monkeypatch.setattr(
        orders,
        "fetch_order_book",
        lambda a: replace(real(a), timestamp=(time.time() - 120) * 1000),
    )
    with pytest.raises(OrderRejectedError, match="old"):
        prepare_order(db, req(source="runtime", action="sell", shares=p["shares"]))


# --- prepare and commit ------------------------------------------------------------


def test_runtime_orders_are_paper_only_before_any_network(
    db: Any, monkeypatch: Any
) -> None:
    import pmbot.trading.orders as orders

    on()
    monkeypatch.setattr(orders, "fetch_order_book", lambda a: pytest.fail("network"))
    with pytest.raises(OrderRejectedError, match="paper-only"):
        prepare_order(db, req(source="runtime", paper=False))


def test_runtime_approval_is_the_setting_not_the_flag(db: Any) -> None:
    with pytest.raises(OrderRejectedError, match="autonomy.paper is off"):
        prepare_order(db, req(source="runtime", approved=True, shares=10))


def test_a_failed_prepare_leaves_no_ledger_row(db: Any) -> None:
    on(mandate__max_shares_per_order=1)
    with pytest.raises(OrderRejectedError):
        prepare_order(db, req(source="runtime", shares=10))
    assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0


def test_a_stale_prepare_is_refused_and_writes_nothing(db: Any) -> None:
    on()
    analyze(db)
    p = prepare_order(db, req(source="runtime", shares=10))
    with pytest.raises(CommitRefusedError, match="stale_prepare"):
        commit_prepared(db, replace(p, fetched_at=p.fetched_at - 6))
    assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_a_buy_after_the_kill_switch_is_refused(db: Any) -> None:
    on()
    analyze(db)
    p = prepare_order(db, req(source="runtime", shares=10))
    set_bot_setting("mandate.kill_switch", True)
    with pytest.raises(CommitRefusedError, match="kill_switch"):
        commit_prepared(db, p)
    assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


@pytest.mark.parametrize("what", ["kill", "setting", "lock"])
def test_a_refusal_that_is_not_about_the_report_is_decided_again(
    db: Any, monkeypatch: Any, what: str
) -> None:
    """§4: the BUY is refused between prepare and commit; next cycle it goes in."""
    from pmbot.risk.mandate import engage_kill_switch, release_kill_switch
    from pmbot.trading import orders
    from pmbot.utils.locks import order_lock

    on()
    markets(monkeypatch, mk(1), mk(2))
    monkeypatch.setattr(orders, "BUY_LOCK_WAIT", 0.02)
    real, held = auto.prepare_order, []

    def prepare(d: Any, r: Any) -> Any:
        p = real(d, r)
        if not held:
            held.append(order_lock(1))
            if what == "kill":
                engage_kill_switch()
            elif what == "setting":
                set_bot_setting("risk.max_drawdown", 0.19)
            else:
                held[0].__enter__()
        return p

    monkeypatch.setattr(auto, "prepare_order", prepare)
    cycle(db)
    assert runtime_positions(db) == []  # the second market is stopped as well
    assert {(d["status"], d["blocked"]) for d in decisions(db)} == {("skipped", 1)}
    if what == "kill":
        release_kill_switch()
    elif what == "lock":
        held[0].__exit__(None, None, None)
    cycle(db)
    assert len(runtime_positions(db)) == 2


def test_an_unknown_outcome_fails_the_step_and_is_not_a_refusal(
    db: Any, monkeypatch: Any
) -> None:
    from pmbot.trading.orders import OrderUnknownError

    on()
    markets(monkeypatch, mk(1), mk(2))
    calls: list[int] = []

    def unknown(*a: Any, **k: Any) -> Any:
        calls.append(1)
        raise OrderUnknownError("timeout after submit")

    monkeypatch.setattr(auto, "commit_prepared", unknown)
    r = cycle(db)
    step = next(s for s in r.steps if s.name == "entries")
    assert step.status == "failed" and len(calls) == 1
    assert decisions(db) == []


def test_what_starts_a_new_epoch(db: Any, monkeypatch: Any) -> None:
    from pmbot.history import versions
    from pmbot.risk.mandate import engage_kill_switch

    on()
    first = sync_epoch(db)
    engage_kill_switch()
    set_bot_setting("mandate.kill_switch", True)
    set_bot_setting("research.daily_limit", 3)
    assert sync_epoch(db) == first
    seen = {first}
    for change in (
        lambda: set_bot_setting("review.min_hold_edge", 0.03),
        lambda: set_bot_setting("research.max_price_move", 0.04),
        lambda: monkeypatch.setenv("PM_BOT_MODEL", "claude-other"),
        lambda: monkeypatch.setattr(versions, "STRATEGY_VERSION", "v9"),
        lambda: monkeypatch.setattr(versions, "prompt_hash", lambda: "x"),
    ):
        change()
        seen.add(sync_epoch(db))
    assert len(seen) == 6


def test_the_fill_uses_the_prepared_book(db: Any, stub_book: Any) -> None:
    on()
    analyze(db)
    p = prepare_order(db, req(source="runtime", shares=10))
    stub_book(BIDS, [("0.9", "100000")])  # the book moves: commit never reads it
    out = commit_prepared(db, p)
    assert out.price == pytest.approx(0.52)


def test_a_decision_hook_that_fails_rolls_back_the_order(db: Any) -> None:
    on()
    analyze(db)
    p = prepare_order(db, req(source="runtime", shares=10))

    def boom(d: Any, out: Any) -> None:
        raise RuntimeError("crash inside the TX")

    with pytest.raises(RuntimeError):
        commit_prepared(db, p, on_commit=boom)
    for t in ("orders", "fills", "positions", "trades"):
        assert db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0


# --- recovery ------------------------------------------------------------------------


def _legacy(db: Any, filled: float = 0.0, exchange_id: str | None = None) -> int:
    m = make_market()
    ref = create_order(
        db,
        {
            "market_id": m.id,
            "slug": m.slug,
            "question": m.question,
            "category": m.category,
            "event_id": m.event_id,
            "asset_id": "yes-asset",
            "side": "yes",
            "action": "buy",
            "order_type": "market",
            "requested_shares": 10,
            "bound": 0.6,
            "mode": "paper",
            "source": "cli",
            "exchange_order_id": exchange_id,
        },
    )
    if filled:
        record_fill(
            db,
            ref,
            fill_id=f"l{ref}",
            shares=filled,
            price=0.5,
            price_source="paper_book",
        )
    return ref


def test_reconcile_repairs_legacy_rows(db: Any) -> None:
    l1, l2, l3 = _legacy(db), _legacy(db, exchange_id="paper-1"), _legacy(db, filled=4)
    fills_before = db.execute("SELECT COUNT(*) FROM fills").fetchone()[0]
    r = reconcile(db)
    st = {o["id"]: o for o in db.execute("SELECT * FROM orders")}
    assert st[l1]["status"] == st[l2]["status"] == "rejected"
    assert st[l3]["status"] == "cancelled" and st[l3]["filled_shares"] == 4
    assert r.repaired == 3 and r.anomalies == []
    assert db.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == fills_before
    assert (
        len(db.execute("SELECT * FROM audit_log WHERE type = 'RECONCILE'").fetchall())
        == 3
    )


def test_an_anomaly_blocks_entries_and_shows_in_status(
    db: Any, monkeypatch: Any
) -> None:
    on()
    markets(monkeypatch, mk(1))
    ref = _legacy(db, filled=4)
    db.execute(
        "UPDATE orders SET status = 'filled', filled_shares = 9 WHERE id = ?", (ref,)
    )
    n_orders = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    r = cycle(db)
    entries = [s for s in r.steps if s.name == "entries"][0]
    assert entries.warning and "anomaly" in entries.warning
    assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == n_orders
    assert db.execute(
        "SELECT 1 FROM audit_log WHERE type = 'AUTONOMY_ANOMALY'"
    ).fetchone()
    try:
        assert "nomal" in run_mod.render_status(run_mod.runtime_status(db))
    finally:
        db.execute("UPDATE orders SET filled_shares = 4 WHERE id = ?", (ref,))


def test_a_failed_reconcile_skips_exits_and_entries(db: Any, monkeypatch: Any) -> None:
    on()
    markets(monkeypatch, make_market())
    monkeypatch.setattr(
        auto, "reconcile", lambda d: (_ for _ in ()).throw(RuntimeError("x"))
    )
    r = cycle(db)
    st = {s.name: s.status for s in r.steps}
    assert st["reconcile"] == "failed" and st["exits"] == st["entries"] == "skipped"
    assert st["scan"] == "ok" and r.status == "partial" and decisions(db) == []


def test_gamma_down_skips_entries_and_exits_still_run(
    db: Any, monkeypatch: Any
) -> None:
    p = _runtime_position(db, monkeypatch)
    monkeypatch.setattr(
        scan,
        "list_top_markets",
        lambda **_: (_ for _ in ()).throw(ConnectionError("gamma")),
    )

    def review(d: Any) -> dict[str, int]:
        auto.current().review_rows = [_review(p, "EXIT")]
        return {}

    monkeypatch.setattr(
        run_mod,
        "STEPS",
        [(n, review if n == "review" else f) for n, f in run_mod.STEPS],
    )
    r = cycle(db)
    st = {s.name: s.status for s in r.steps}
    assert st["scan"] == "failed" and st["entries"] == "skipped" and st["exits"] == "ok"
    assert runtime_positions(db) == []


def test_degraded_mode_suspends_entries_then_clears(db: Any, monkeypatch: Any) -> None:
    on()
    markets(monkeypatch, make_market())
    db.execute(
        "INSERT INTO runs (started_at, status, steps_json) VALUES (?, 'partial', '[]')",
        (now_sec(),),
    )
    r = cycle(db)
    e = [s for s in r.steps if s.name == "entries"][0]
    assert (
        e.warning
        and "degraded: previous cycle" in e.warning
        and runtime_positions(db) == []
    )
    cycle(db)  # the previous cycle was clean
    assert len(runtime_positions(db)) == 1


def test_one_candidates_book_failing_is_rejected_others_continue(
    db: Any, monkeypatch: Any
) -> None:
    import pmbot.trading.orders as orders

    on()
    ms = [mk(1), mk(2), mk(3)]
    markets(monkeypatch, *ms)
    real = orders.fetch_order_book
    calls = {"n": 0}

    def flaky(asset: str) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("book down")
        return real(asset)

    monkeypatch.setattr(auto, "fetch_order_book", flaky)
    set_bot_setting("autonomy.max_entries_per_cycle", 5)
    cycle(db)
    st = [d["status"] for d in decisions(db, kind="entry")]
    assert st.count("rejected") == 1 and st.count("filled") == 2


# --- epochs and attribution ----------------------------------------------------------


def test_epochs_start_and_rotate_on_a_guarded_setting(db: Any) -> None:
    execute_order(db, req(shares=10))  # a manual position open before epoch 1
    on()
    assert sync_epoch(db) == 1
    e1 = db.execute("SELECT * FROM autonomy_epochs WHERE id = 1").fetchone()
    assert e1["bankroll"] == 1000 and len(json.loads(e1["inventory_json"])) == 1
    assert sync_epoch(db) == 1
    set_bot_setting("risk.max_spread", 0.04)
    assert sync_epoch(db) == 2
    assert (
        db.execute("SELECT end_reason FROM autonomy_epochs WHERE id = 1").fetchone()[0]
        == "settings changed"
    )


def test_pnl_belongs_to_the_opening_epoch(db: Any, monkeypatch: Any) -> None:
    execute_order(db, req(shares=10, market=mk(9)))  # manual: never runtime P&L
    p = _runtime_position(db, monkeypatch)
    set_bot_setting("risk.max_spread", 0.04)
    assert sync_epoch(db) == 2
    _exits(db, [_review(p, "EXIT")])
    e2, e1 = epoch_pnl(db)
    assert e1.positions == 1 and e1.final is False or e1.open_positions == 0
    assert e1.realized == pytest.approx((0.48 - 0.52) * p["shares"], abs=0.01)
    assert e2.positions == 0 and e2.realized == 0
    inv = json.loads(
        db.execute(
            "SELECT inventory_json FROM autonomy_epochs WHERE id = 2"
        ).fetchone()[0]
    )
    assert {i["id"] for i in inv} >= {p["id"]}


def test_fees_unknown_positions_are_excluded_and_counted(
    db: Any, monkeypatch: Any
) -> None:
    p = _runtime_position(db, monkeypatch)
    db.execute("UPDATE positions SET fees_unknown = 1 WHERE id = ?", (p["id"],))
    (e,) = epoch_pnl(db)
    assert e.excluded_fees_unknown == 1 and e.realized == 0


# --- invariants ----------------------------------------------------------------------


def test_the_runtime_never_builds_a_live_order_request() -> None:
    for path in (Path(run_mod.__file__), Path(auto.__file__)):
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", "") == "OrderRequest"
            ):
                kw = {k.arg: k.value for k in node.keywords}
                assert (
                    isinstance(kw.get("paper"), ast.Constant)
                    and kw["paper"].value is True
                )
                assert (
                    isinstance(kw.get("source"), ast.Constant)
                    and kw["source"].value == "runtime"
                )


def test_the_same_research_calls_with_autonomy_on_and_off(
    home: Path, stub_book: Any, monkeypatch: Any
) -> None:
    calls = []
    for flag in (False, True):
        p = Prov()
        monkeypatch.setattr(scan, "create_research_provider", lambda model=None, p=p: p)
        set_bot_setting("autonomy.paper", flag)
        stub_book(BIDS, ASKS)
        markets(monkeypatch, make_market())
        cycle(create_db(":memory:"))
        calls.append(p.calls)
    assert calls[0] == calls[1] == 1


def test_a_shadow_report_is_never_a_candidate(db: Any, monkeypatch: Any) -> None:
    on()
    markets(monkeypatch, make_market())
    analyze(db)
    db.execute("UPDATE research_reports SET shadow = 1")
    ctx = auto.begin_cycle(5)
    ctx.scan = NS(
        rows=[NS(market_id="501", stale=None, report_id=1)],
        markets={"501": make_market()},
    )
    assert auto._candidates(db, ctx)[0] == []


# --- status --------------------------------------------------------------------------


def test_status_shows_autonomy_lines(db: Any, monkeypatch: Any) -> None:
    _runtime_position(db, monkeypatch)
    text = run_mod.render_status(run_mod.runtime_status(db))
    assert "Autonomy       on (paper) · epoch 1" in text
    assert "entries today 1/5" in text and "open 1/10" in text
    assert "Runtime P&L    epoch 1" in text and "Last decisions entry" in text


def test_status_has_no_autonomy_lines_before_it_ever_ran(db: Any) -> None:
    assert "Autonomy" not in run_mod.render_status(run_mod.runtime_status(db))


# --- kill -9 (§4.3) --------------------------------------------------------------------

CHAOS = r"""
import os, signal, sys
sys.path.insert(0, {tests!r})
os.environ["PM_BOT_HOME"] = {home!r}
os.environ["PM_BOT_PAPER"] = "true"
from types import SimpleNamespace as NS
from conftest import make_market
from test_history import Prov
import pmbot.polymarket.clob_fees as clob_fees
import pmbot.research as research
from pmbot.autonomy import steps as auto
from pmbot.commands import run as run_mod, scan
import pmbot.commands.review as review_mod, pmbot.eval.settle as settle_mod
from pmbot.db import create_db
from pmbot.polymarket import fresh
from pmbot.polymarket.public import MarketFetch, set_public_client_for_tests
from pmbot.utils.bot_config import set_bot_setting

m = make_market()
book = NS(asset_id="yes-asset", timestamp=None,
          bids=[NS(price="0.48", size="1000")], asks=[NS(price="0.52", size="100000")])
set_public_client_for_tests(NS(get_order_book=lambda **_: book))
clob_fees.fee_schedule_mismatch = lambda mk: None
p = Prov()
research.create_research_provider = scan.create_research_provider = lambda model=None: p
def fetch(ids, *, closed=None):
    return MarketFetch(markets={{}} if closed else {{m.id: m}})
scan.list_top_markets = lambda **_: [m]
review_mod.fetch_markets_by_ids = settle_mod.fetch_markets_by_ids = fetch
fresh.fetcher = lambda ids: fetch(ids)
set_bot_setting("autonomy.paper", True)
set_bot_setting("history.book_levels", 0)

def die(*a, **k):
    os.kill(os.getpid(), signal.SIGKILL)

point = {point!r}
real_commit = auto.commit_prepared
if point == "in_tx":
    def commit(db, p, **kw):
        hook = kw.pop("on_commit")
        def boom(d, out):
            hook(d, out)
            die()
        return real_commit(db, p, on_commit=boom, **kw)
    auto.commit_prepared = commit
elif point == "after_commit":
    def commit(db, p, **kw):
        real_commit(db, p, **kw)
        die()
    auto.commit_prepared = commit
elif point == "before_commit":
    auto.commit_prepared = lambda db, p, **kw: die()
elif point == "prepare":
    auto.prepare_order = lambda db, r: die()
elif point in ("after_order_insert", "after_fill"):
    import pmbot.trading.orders as orders, pmbot.trading.ledger as ledger
    name = "create_order" if point == "after_order_insert" else "record_fill"
    real = getattr(orders, name)
    def wrapped(*a, **k):
        real(*a, **k)
        die()
    setattr(orders, name, wrapped)
run_mod.run_cycle(create_db({path!r}))
"""


@pytest.mark.parametrize(
    "point",
    [
        "prepare",
        "before_commit",
        "after_order_insert",
        "after_fill",
        "in_tx",
        "after_commit",
    ],
)
def test_kill_9_at_any_point_leaves_a_consistent_ledger(
    tmp_path: Path, monkeypatch: Any, point: str
) -> None:
    import subprocess
    import sys

    move_home(monkeypatch, tmp_path)
    path = str(tmp_path / "bot.db")
    script = CHAOS.format(
        tests=str(Path(__file__).parent), home=str(tmp_path), path=path, point=point
    )
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=60
    )
    assert proc.returncode == -9, proc.stderr.decode()[-2000:]
    db = create_db(path)
    r = reconcile(db)
    assert r.anomalies == []
    assert_consistent(db)
    orders = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    ds = decisions(db, kind="entry")
    if point == "after_commit":
        assert orders == 1 and [d["status"] for d in ds] == ["filled"]
        assert len(runtime_positions(db)) == 1
    else:  # nothing of the order survived: no row, no fill, no decision
        assert orders == 0 and ds == []
        assert db.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0


# --- more acceptance criteria ----------------------------------------------------------


def _anomaly(db: Any, kind: str, monkeypatch: Any) -> None:
    """Insert one §4.4 anomaly directly."""
    if kind == "pending_decision":
        auto.insert_decision(
            db, run_id=1, kind="entry", market_id="x", status="pending"
        )
    elif kind == "decision_order_not_final":
        ref = _legacy(db)
        db.execute("UPDATE orders SET status = 'open' WHERE id = ?", (ref,))
        auto.insert_decision(
            db, run_id=1, kind="entry", market_id="x", status="unfilled", order_ref=ref
        )
    elif kind == "order_fills_mismatch":
        ref = _legacy(db, filled=4)
        db.execute(
            "UPDATE orders SET status = 'filled', filled_shares = 9 WHERE id = ?",
            (ref,),
        )
    elif kind == "position_fills_mismatch":
        p = _runtime_position(db, monkeypatch, mk(7))
        db.execute("UPDATE positions SET shares = shares + 3 WHERE id = ?", (p["id"],))


def _clear(db: Any) -> None:
    db.execute(
        "DELETE FROM autonomy_decisions WHERE status = 'pending' OR order_ref IN (SELECT id FROM orders WHERE status = 'open')"
    )
    db.execute("UPDATE orders SET status = 'rejected' WHERE status = 'open'")
    db.execute(
        "UPDATE orders SET filled_shares = (SELECT COALESCE(SUM(shares), 0) FROM fills WHERE order_ref = orders.id)"
    )
    for p in db.execute("SELECT * FROM positions WHERE status = 'open'").fetchall():
        db.execute(
            "UPDATE positions SET shares = ? WHERE id = ?",
            (position_fill_shares(db, p), p["id"]),
        )


@pytest.mark.parametrize(
    "kind",
    [
        "pending_decision",
        "decision_order_not_final",
        "order_fills_mismatch",
        "position_fills_mismatch",
    ],
)
def test_each_anomaly_blocks_entries_only(db: Any, monkeypatch: Any, kind: str) -> None:
    on()
    _anomaly(db, kind, monkeypatch)
    markets(monkeypatch, mk(1), mk(7))
    n_orders = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    try:
        r = cycle(db)
        st = {s.name: s for s in r.steps}
        assert st["exits"].status == "ok"
        assert "anomaly" in (st["entries"].warning or "")
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == n_orders
        found = [
            json.loads(a[0])["kind"]
            for a in db.execute(
                "SELECT payload FROM audit_log WHERE type = 'AUTONOMY_ANOMALY'"
            )
        ]
        assert kind in found
        assert "Anomaly" in run_mod.render_status(run_mod.runtime_status(db))
    finally:
        _clear(db)


def test_degraded_mode_on_each_condition(db: Any) -> None:
    ctx = auto.begin_cycle(50)
    assert auto.degraded_reason(db, ctx) is None
    ctx.failed_steps = ["settlements"]
    assert "step failed" in (auto.degraded_reason(db, ctx) or "")
    ctx.failed_steps = []
    ctx.researched, ctx.research_failed = 1, 2
    assert "research failed" in (auto.degraded_reason(db, ctx) or "")
    ctx.researched, ctx.research_failed = 0, 0
    ctx.research_blocked = "no credit"
    assert "research blocked" in (auto.degraded_reason(db, ctx) or "")
    ctx.research_blocked = None
    ctx.reconcile = NS(anomalies=[Anomaly("x", "x")])
    assert "anomaly" in (auto.degraded_reason(db, ctx) or "")
    ctx.reconcile = None
    db.execute(
        "INSERT INTO runs (id, started_at, status, steps_json) VALUES (49, ?, 'blocked', '[]')",
        (now_sec(),),
    )
    assert "previous cycle #49 was blocked" in (auto.degraded_reason(db, ctx) or "")


def test_degraded_mode_on_failed_books(db: Any, monkeypatch: Any) -> None:
    on()
    markets(monkeypatch, mk(1), mk(2))
    monkeypatch.setattr(
        auto, "fetch_order_book", lambda a: (_ for _ in ()).throw(ConnectionError("x"))
    )
    r = cycle(db)
    e = [s for s in r.steps if s.name == "entries"][0]
    assert (
        "market data failed to fetch" in (e.warning or "")
        and runtime_positions(db) == []
    )


def test_degraded_mode_still_sells_exactly_the_held_shares(
    db: Any, monkeypatch: Any
) -> None:
    p = _runtime_position(db, monkeypatch)
    db.execute(
        "INSERT INTO runs (started_at, status, steps_json) VALUES (?, 'partial', '[]')",
        (now_sec(),),
    )
    with pytest.raises(OrderRejectedError, match="cannot sell"):
        prepare_order(
            db, req(source="runtime", action="sell", shares=p["shares"] + 0.5)
        )
    assert _exits(db, [_review(p, "EXIT")], run_id=1000)["exits"] == 1


def test_no_depth_within_the_bound_is_unfilled_and_books_nothing(
    db: Any, stub_book: Any
) -> None:
    # A runtime BUY with no depth is refused at prepare (no edge at the walk);
    # the outcome → decision mapping is checked on a manual limit order.
    stub_book(BIDS, [("0.95", "100000")])
    out = execute_order(db, req(shares=10, limit_price=0.55))
    assert out.shares == 0 and auto.decision_status(out) == "unfilled"
    assert get_open_positions(db, True) == []
    assert db.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0


def test_a_decision_records_its_book_ages_and_commit_time(
    db: Any, monkeypatch: Any
) -> None:
    on()
    markets(monkeypatch, make_market())
    cycle(db)
    (d,) = decisions(db, kind="entry")
    assert d["decision_book_at"] <= d["prepared_book_at"] <= d["committed_at"]
