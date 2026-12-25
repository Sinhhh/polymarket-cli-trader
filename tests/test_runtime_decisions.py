"""The runtime records its entry decisions as analyze does (roadmap v0.11.1 §8.2)."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import make_market
from pmbot.cli.parse_args import parse_args
from pmbot.commands.misc import handle_backtest
from pmbot.eval.kelly import load_decisions, run_kelly_backtest
from pmbot.history import store
from pmbot.polymarket.types import FeeParams
from pmbot.trading.fees import fill_fee
from pmbot.utils.bot_config import set_bot_setting
from test_autonomy import (  # noqa: F401
    cycle,
    db,
    decisions,
    home,
    markets,
    mk,
    on,
    prov,
)
from test_history import analyze


@pytest.fixture(autouse=True)
def snapshots(home: Any) -> None:  # noqa: F811
    set_bot_setting("history.book_levels", 5)  # the default; conftest writes 0


def recorded(db: Any) -> list[dict[str, Any]]:  # noqa: F811
    return store.events(db, store.DECISION)


@pytest.fixture
def fee_market(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A market with a taker fee, confirmed by the exchange's own schedule."""
    from pmbot.polymarket import clob_fees
    from pmbot.trading import ai_policy

    fee = FeeParams(rate=0.05)
    monkeypatch.setattr(
        ai_policy,
        "check_fee_schedule",
        lambda m: clob_fees.FeeCheck("match", fee, fee, None),
    )
    return make_market(fee=fee)


def test_one_entry_gives_one_decision_that_replays_to_the_same_size(
    db: Any, monkeypatch: Any, fee_market: Any  # noqa: F811
) -> None:
    on()
    markets(monkeypatch, fee_market)
    cycle(db)
    (d,) = decisions(db, kind="entry")
    assert d["status"] == "filled"
    (e,) = recorded(db)
    assert e["payload"]["source"] == "runtime" and e["payload"]["mode"] == "paper"
    assert d["decision_event_id"] == e["id"]
    assert e["payload"]["kelly"]["shares"] == d["shares"]
    assert e["payload"]["pit_ok"] and e["payload"]["snapshot_id"]
    # No shadow position: the paper position is the real record.
    assert store.events(db, store.SHADOW_OPEN) == []

    bt = run_kelly_backtest(db)
    (bet,) = next(r for r in bt.results if r.policy.name == "pmbot").bets
    assert bet.shares == d["shares"] and bet.source == "runtime"
    fee = fill_fee(fee_market.fee, [(bet.shares, 0.52, "taker")]).fee
    assert bet.cost == pytest.approx(bet.shares * 0.52 + (fee or 0), abs=0.01)


def test_the_replay_keeps_the_recorded_per_order_cap(
    db: Any, monkeypatch: Any  # noqa: F811
) -> None:
    on(mandate__max_notional_per_order=20)
    markets(monkeypatch, make_market())
    cycle(db)
    (d,) = decisions(db, kind="entry")
    bt = run_kelly_backtest(db)
    (bet,) = next(r for r in bt.results if r.policy.name == "pmbot").bets
    assert d["shares"] == bet.shares <= 20 / 0.52


def test_a_skipped_entry_is_recorded_and_a_repeat_is_not(
    db: Any, monkeypatch: Any  # noqa: F811
) -> None:
    on(autonomy__min_net_edge=0.2)
    markets(monkeypatch, make_market())
    cycle(db)
    cycle(db)
    (d,) = decisions(db, kind="entry")
    (e,) = recorded(db)
    assert d["status"] == "skipped" and d["decision_event_id"] == e["id"]


def test_blocked_and_retryable_refusals_record_no_decision(
    db: Any, monkeypatch: Any  # noqa: F811
) -> None:
    from pmbot.autonomy import steps
    from pmbot.trading.orders import ReadFailedError

    on(autonomy__max_entries_per_cycle=1)
    markets(monkeypatch, mk(0), mk(1))
    real = steps.prepare_order
    fail = True

    def prepare(conn: Any, req: Any) -> Any:
        if fail:
            raise ReadFailedError("book not read")
        return real(conn, req)

    monkeypatch.setattr(steps, "prepare_order", prepare)
    cycle(db)
    assert decisions(db) and all(d["retryable"] for d in decisions(db))
    assert recorded(db) == []
    fail = False
    cycle(db)
    ds = decisions(db)
    assert [d["status"] for d in ds].count("filled") == 1
    assert any(d["blocked"] for d in ds)
    (e,) = recorded(db)  # the filled one only
    assert [d["status"] for d in ds if d["decision_event_id"] == e["id"]] == ["filled"]


def test_history_off_still_trades(db: Any, monkeypatch: Any) -> None:  # noqa: F811
    on(history__enabled=False)
    markets(monkeypatch, make_market())
    cycle(db)
    (d,) = decisions(db, kind="entry")
    assert d["status"] == "filled" and d["decision_event_id"] is None
    assert recorded(db) == []


def test_analyze_and_the_runtime_record_the_same_fields(
    db: Any, monkeypatch: Any  # noqa: F811
) -> None:
    on()
    analyze(db, market=mk(1))
    markets(monkeypatch, mk(2))
    cycle(db)
    a, r = (e["payload"] for e in recorded(db))
    assert (a["source"], r["source"]) == ("cli", "runtime")
    assert set(a) == set(r) and set(a["kelly"]) == set(r["kelly"])
    same = ("model_prob", "p_low", "p_high", "edge", "net_edge", "config")
    assert set(a["timing"]) == set(r["timing"])
    assert {k: a[k] for k in same} == {k: r[k] for k in same}


def test_an_ai_order_names_its_report(db: Any, monkeypatch: Any) -> None:  # noqa: F811
    on()
    markets(monkeypatch, make_market())
    cycle(db)
    (d,) = decisions(db, kind="entry")
    o = db.execute("SELECT report_id FROM orders").fetchone()
    assert o["report_id"] == d["report_id"] is not None


def test_kelly_results_by_source(db: Any, monkeypatch: Any) -> None:  # noqa: F811
    on()
    analyze(db, market=mk(1))
    analyze(db, market=mk(2))
    markets(monkeypatch, mk(2))
    cycle(db)
    assert {d.source for d in load_decisions(db)[0]} == {"cli", "runtime"}
    bt = run_kelly_backtest(db)
    # Each source has a bankroll of its own: the runtime's entry on m2 counts
    # there, although analyze decided on the same market first.
    got = {s.source: (s.decisions, s.markets, len(s.result.bets)) for s in bt.by_source}
    assert got == {"cli": (2, 2, 2), "runtime": (1, 1, 1)}
    text = handle_backtest(parse_args(["backtest", "--mode", "kelly"]), db).human
    assert "By source" in text and "runtime" in text


def test_one_source_needs_no_breakdown(db: Any) -> None:  # noqa: F811
    analyze(db, market=mk(1))
    text = handle_backtest(parse_args(["backtest", "--mode", "kelly"]), db).human
    assert "By source" not in text
