"""Kelly backtest: sizing policies replayed on recorded decisions and books."""

from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any

import pytest

from conftest import move_home
from pmbot.cli.parse_args import parse_args
from pmbot.db import create_db, now_sec
from pmbot.eval.kelly import (
    FLAT_STAKE_PCT,
    POLICIES,
    load_decisions,
    run_kelly_backtest,
)
from pmbot.history import store
from pmbot.polymarket.types import NO_FEES, BookLevel
from pmbot.risk.kelly import kelly_on_books

NOW = now_sec()
DAY = 86400
DEEP = [[0.40, 1e6]]


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


def snapshot(
    at: int,
    yes_asks: list[list[float]] | None,
    no_asks: list[list[float]] | None,
    available: int | None = None,
) -> str:
    sid = store.new_snapshot_id(at)

    def side(asks: list[list[float]] | None) -> dict[str, Any]:
        if asks is None:
            return {"status": "missing"}
        return {
            "status": "ok",
            "asks": asks,
            "bids": [],
            "levels_available": {"asks": available or len(asks), "bids": 0},
        }

    assert (
        store.append_snapshot(
            {"snapshot_id": sid, "books": {"yes": side(yes_asks), "no": side(no_asks)}},
            at,
        )
        is None
    )
    return sid


def decide(
    db: Any,
    market: str,
    q: float,
    *,
    at: int,
    yes: list[list[float]] | None = DEEP,
    no: list[list[float]] | None = None,
    low: float | None = None,
    high: float | None = None,
    multiplier: float = 0.5,
    reasons: list[str] | None = None,
    failed: list[str] | None = None,
    timing: str = "PRE_EVENT",
    pit_ok: bool = True,
    available: int | None = None,
    book: bool = True,
    event_start: str | None = None,
) -> None:
    sid = snapshot(at, yes, no, available) if book else None
    store.record_event(
        db,
        store.DECISION,
        market,
        {
            "decision_at": at,
            "pit_ok": pit_ok,
            "market": {
                "id": market,
                "slug": f"slug-{market}",
                "category": "Sports",
                "event_start": event_start,
            },
            "timing": {"status": timing},
            "snapshot_id": sid,
            "model_prob": q,
            "p_low": low,
            "p_high": high,
            "kelly": {
                "multiplier": multiplier,
                "multiplier_reasons": reasons or [],
                "liquidity_haircut": 1.0,
            },
            "risk_gate": {
                "passed": not failed,
                "failed": [{"name": n, "reason": "x"} for n in failed or []],
            },
            "config": {"risk.max_position_pct": 0.10, "risk.min_edge_threshold": 0.05},
        },
    )


def resolve(db: Any, market: str, yes: bool, closed: int) -> None:
    store.record_event(
        db, store.RESOLUTION, market, {"yes_won": yes, "closed_ts": closed}
    )


def by_name(bt: Any) -> dict[str, Any]:
    return {r.policy.name: r for r in bt.results}


def expected(q: float, asks: list[list[float]], bankroll: float, mult: float) -> Any:
    return kelly_on_books(
        fee=NO_FEES,
        model_prob=q,
        yes_asks=[BookLevel(p, s) for p, s in asks],
        no_asks=None,
        bankroll=bankroll,
        multiplier=mult,
        max_position_pct=0.10,
        min_edge=0.05,
    )


class TestReplay:
    def test_bet_matches_the_sizer_on_the_recorded_book(self) -> None:
        db = create_db(":memory:")
        decide(db, "m1", 0.55, at=NOW - 3 * DAY)
        resolve(db, "m1", True, NOW - DAY)
        r = by_name(run_kelly_backtest(db, start=1000))
        k = expected(0.55, DEEP, 1000, 0.5)
        [bet] = r["pmbot"].bets
        assert (bet.side, bet.shares) == (
            "yes",
            k.shares,
        ) and bet.cost == pytest.approx(k.dollars)
        assert bet.won and bet.pnl == pytest.approx(k.shares - k.dollars)
        assert r["pmbot"].equity == pytest.approx(1000 + bet.pnl)
        assert r["pmbot"].log_growth == pytest.approx(
            math.log(r["pmbot"].equity / 1000)
        )

    def test_multipliers_order_the_stakes(self) -> None:
        db = create_db(":memory:")
        # A small edge: no policy reaches the 10% position cap.
        decide(db, "m1", 0.47, at=NOW - 3 * DAY)
        resolve(db, "m1", False, NOW - DAY)
        r = by_name(run_kelly_backtest(db, start=1000))
        stakes = [r[n].bets[0].cost for n in ("full", "half", "quarter")]
        assert stakes[0] > stakes[1] > stakes[2] > 0
        assert stakes[1] == pytest.approx(2 * stakes[2], rel=0.01)
        # Lost: each loses exactly its stake, and the drawdown is that share of the bankroll.
        assert r["full"].pnl == pytest.approx(-stakes[0])
        assert r["full"].max_drawdown == pytest.approx(stakes[0] / 1000, rel=1e-6)

    def test_pmbot_uses_the_recorded_multiplier(self) -> None:
        db = create_db(":memory:")
        decide(
            db,
            "m1",
            0.47,
            at=NOW - 3 * DAY,
            multiplier=0.25,
            reasons=["low confidence"],
        )
        resolve(db, "m1", True, NOW - DAY)
        r = by_name(run_kelly_backtest(db, start=1000))
        assert r["pmbot"].bets[0].shares == r["quarter"].bets[0].shares

    def test_one_bankroll_in_time_order(self) -> None:
        db = create_db(":memory:")
        decide(db, "a", 0.47, at=NOW - 5 * DAY)
        decide(db, "b", 0.47, at=NOW - 4 * DAY)  # while a is open: less cash
        resolve(db, "a", True, NOW - 3 * DAY)
        decide(db, "c", 0.47, at=NOW - 2 * DAY)  # after a paid out: more cash
        resolve(db, "b", False, NOW - DAY)
        resolve(db, "c", False, NOW - DAY)
        bets = {
            b.market_id: b
            for b in by_name(run_kelly_backtest(db, start=1000))["full"].bets
        }
        a, b, c = bets["a"], bets["b"], bets["c"]
        assert b.bankroll_at_entry == pytest.approx(1000 - a.cost)
        assert c.bankroll_at_entry == pytest.approx(1000 - a.cost + a.shares - b.cost)
        assert b.cost < a.cost < c.cost

    def test_one_position_per_market(self) -> None:
        db = create_db(":memory:")
        decide(db, "m1", 0.55, at=NOW - 4 * DAY, low=0.5, high=0.6)
        decide(db, "m1", 0.60, at=NOW - 3 * DAY, low=0.5, high=0.7)
        resolve(db, "m1", True, NOW - DAY)
        bt = run_kelly_backtest(db, start=1000)
        assert bt.decisions == 2 and all(len(r.bets) == 1 for r in bt.results)

    def test_unresolved_positions_are_held_at_cost(self) -> None:
        db = create_db(":memory:")
        decide(db, "m1", 0.55, at=NOW - DAY)
        bt = run_kelly_backtest(db, start=1000)
        r = by_name(bt)["pmbot"]
        assert r.resolved == [] and r.open_cost > 0 and r.equity == pytest.approx(1000)
        assert any("not resolved yet" in w for w in bt.warnings)


class TestPolicies:
    def test_range_low_sizes_at_the_unfavourable_end(self) -> None:
        db = create_db(":memory:")
        decide(db, "m1", 0.55, at=NOW - 3 * DAY, low=0.50, high=0.62)
        decide(db, "m2", 0.55, at=NOW - 3 * DAY)  # no range: range-low does not bet
        resolve(db, "m1", True, NOW - DAY)
        resolve(db, "m2", True, NOW - DAY)
        r = by_name(run_kelly_backtest(db, start=1000))
        [low] = r["range-low"].bets
        assert (
            low.market_id == "m1"
            and low.shares == expected(0.50, DEEP, 1000, 0.5).shares
        )
        assert low.shares < next(
            b.shares for b in r["pmbot"].bets if b.market_id == "m1"
        )
        assert r["range-low"].skipped == 1

    def test_range_low_on_no_uses_the_high_end(self) -> None:
        db = create_db(":memory:")
        decide(
            db,
            "m1",
            0.30,
            at=NOW - 3 * DAY,
            yes=[[0.45, 1e6]],
            no=[[0.55, 1e6]],
            low=0.25,
            high=0.38,
        )
        resolve(db, "m1", False, NOW - DAY)
        r = by_name(run_kelly_backtest(db, start=1000))
        [bet] = r["range-low"].bets
        k = kelly_on_books(
            fee=NO_FEES,
            model_prob=0.38,
            yes_asks=None,
            no_asks=[BookLevel(0.55, 1e6)],
            bankroll=1000,
            multiplier=0.5,
            max_position_pct=0.10,
            min_edge=0.05,
        )
        assert bet.side == "no" and bet.shares == k.shares and bet.won

    def test_flat_stake(self) -> None:
        db = create_db(":memory:")
        decide(db, "m1", 0.55, at=NOW - 3 * DAY)
        decide(db, "m2", 0.42, at=NOW - 3 * DAY)  # 2pp edge: below the 5pp minimum
        resolve(db, "m1", True, NOW - DAY)
        resolve(db, "m2", True, NOW - DAY)
        r = by_name(run_kelly_backtest(db, start=1000))["flat-2%"]
        [bet] = r.bets
        assert bet.market_id == "m1" and bet.cost == pytest.approx(
            FLAT_STAKE_PCT * 1000, abs=0.01
        )

    def test_no_share_above_the_minimum_edge_price(self) -> None:
        db = create_db(":memory:")
        # Only 50 shares at 0.40; the rest at 0.52 leaves 3pp edge (below 5pp).
        decide(db, "m1", 0.55, at=NOW - 3 * DAY, yes=[[0.40, 50], [0.52, 1e6]])
        resolve(db, "m1", True, NOW - DAY)
        for r in run_kelly_backtest(db, start=1000).results:
            assert all(
                b.shares <= 50 and b.vwap == pytest.approx(0.40) for b in r.bets
            ), r.policy.name

    def test_policies_list(self) -> None:
        assert [p.name for p in POLICIES] == [
            "pmbot",
            "full",
            "half",
            "quarter",
            "range-low",
            "flat-2%",
        ]


class TestExclusions:
    def test_reasons(self) -> None:
        db = create_db(":memory:")
        t = NOW - 3 * DAY
        decide(db, "ok", 0.55, at=t)
        decide(db, "inplay", 0.55, at=t, timing="IN_PLAY")
        from datetime import UTC, datetime

        decide(
            db,
            "started",
            0.55,
            at=t,
            event_start=datetime.fromtimestamp(t - 60, UTC).isoformat(),
        )
        decide(db, "late", 0.55, at=NOW - DAY + 60)
        decide(db, "pit", 0.55, at=t, pit_ok=False)
        decide(db, "thin", 0.55, at=t, failed=["liquidity"])
        decide(
            db, "sized-gate", 0.55, at=t, failed=["concentration"]
        )  # size gate: re-applied, kept
        decide(db, "gradeD", 0.55, at=t, reasons=["evidence D"])
        decide(db, "nobook", 0.55, at=t, book=False)
        decide(db, "empty", 0.55, at=t, yes=None, no=None)
        for m in ("ok", "late", "sized-gate"):
            resolve(db, m, True, NOW - DAY)
        decisions, excluded = load_decisions(db)
        assert sorted(d.market_id for d in decisions) == ["ok", "sized-gate"]
        assert excluded == {
            "not pre-event": 2,
            "made after the market closed": 1,
            "data after the decision": 1,
            "liquidity or sanity gate failed": 1,
            "evidence grade D": 1,
            "no recorded order book": 2,
        }

    def test_category_filter(self) -> None:
        db = create_db(":memory:")
        decide(db, "m1", 0.55, at=NOW - DAY)
        assert len(load_decisions(db, category="sports")[0]) == 1
        assert load_decisions(db, category="Politics")[0] == []

    def test_depth_truncation_is_flagged(self) -> None:
        db = create_db(":memory:")
        five = [[0.40 + i * 0.005, 10] for i in range(5)]
        decide(db, "m1", 0.60, at=NOW - 3 * DAY, yes=five, available=9)
        resolve(db, "m1", True, NOW - DAY)
        bt = run_kelly_backtest(db, start=1000)
        assert by_name(bt)["full"].depth_truncated == 1
        assert any("history.book_levels" in w for w in bt.warnings)

    def test_small_sample_warning(self) -> None:
        db = create_db(":memory:")
        decide(db, "m1", 0.55, at=NOW - 3 * DAY)
        resolve(db, "m1", True, NOW - DAY)
        assert any(
            "noise, not evidence" in w
            for w in run_kelly_backtest(db, start=1000).warnings
        )


class TestCommand:
    @pytest.fixture(autouse=True)
    def offline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pmbot.commands import misc

        def boom(db: Any) -> Any:
            raise ConnectionError("offline")

        monkeypatch.setattr(misc, "sync_settlements", boom)

    def test_table_and_csv(self, tmp_path: Path) -> None:
        from pmbot.commands.misc import handle_backtest

        db = create_db(":memory:")
        decide(db, "m1", 0.55, at=NOW - 3 * DAY, low=0.5, high=0.6)
        resolve(db, "m1", True, NOW - DAY)
        out = tmp_path / "k.csv"
        res = handle_backtest(
            parse_args(["backtest", "--mode", "kelly", "--export", str(out)]), db
        )
        assert (
            "Kelly backtest — last 180 days" in res.human and "range-low" in res.human
        )
        assert (
            "recorded no fee schedule: replayed gross" in res.human
            and "Could not refresh resolutions" in res.human
        )
        assert "1 decision(s) replayed on 1 market(s) (1 resolved)" in res.human
        rows = list(csv.DictReader(out.open()))
        assert len(rows) == 6 and {r["policy"] for r in rows} == {
            p.name for p in POLICIES
        }
        assert all(r["outcome"] == "YES" for r in rows)

    def test_empty(self) -> None:
        from pmbot.commands.misc import handle_backtest

        res = handle_backtest(
            parse_args(["backtest", "--mode", "kelly"]), create_db(":memory:")
        )
        assert "No replayable decisions yet" in res.human
