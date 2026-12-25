"""Exit backtest: exit rules vs. holding, replayed on recorded review observations."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

import pytest

from pmbot.cli.parse_args import parse_args
from pmbot.db import create_db, now_sec
from pmbot.eval.exits import RULES, load_positions, run_exit_backtest
from pmbot.history import store

NOW = now_sec()
HOUR = 3600


def observe(
    db: Any,
    market: str,
    *,
    at: int,
    pid: int = 1,
    mode: str = "shadow",
    side: str = "yes",
    shares: float = 100,
    entry: float = 0.40,
    action: str = "HOLD",
    edge: float | None = 0.10,
    edge_low: float | None = 0.02,
    vwap: float | None = 0.50,
    liquidatable: float | None = None,
    pit_ok: bool = True,
) -> None:
    store.record_event(
        db,
        store.REVIEW_OBSERVATION,
        market,
        {
            "mode": mode,
            "position_id": pid,
            "market_id": market,
            "slug": f"slug-{market}",
            "side": side,
            "shares": shares,
            "avg_price": entry,
            "observed_at": at,
            "pit_ok": pit_ok,
            "action": action,
            "hold_edge": edge,
            "hold_edge_low": edge_low,
            "gross_vwap": vwap,
            "liquidatable_shares": shares if liquidatable is None else liquidatable,
            "timing": "PRE_EVENT",
        },
    )


def resolve(db: Any, market: str, yes: bool, closed: int = NOW - HOUR) -> None:
    store.record_event(
        db, store.RESOLUTION, market, {"yes_won": yes, "closed_ts": closed}
    )


def rules(bt: Any, source: str = "shadow") -> dict[str, Any]:
    s = next(x for x in bt.sources if x.source == source)
    return {r.rule.name: r for r in s.results}


class TestReplay:
    def test_hold_is_the_resolution_payout(self) -> None:
        db = create_db(":memory:")
        observe(db, "m1", at=NOW - 10 * HOUR)
        resolve(db, "m1", True)
        r = rules(run_exit_backtest(db))
        assert r["hold"].pnl == pytest.approx(100 * (1 - 0.40))
        # Nothing triggered: every rule equals holding.
        assert all(x.exits == 0 and x.vs_hold == pytest.approx(0) for x in r.values())

    def test_pmbot_sells_at_the_first_exit(self) -> None:
        db = create_db(":memory:")
        observe(db, "m1", at=NOW - 10 * HOUR, action="HOLD", vwap=0.50)
        observe(db, "m1", at=NOW - 8 * HOUR, action="EXIT", edge=-0.08, vwap=0.70)
        observe(db, "m1", at=NOW - 6 * HOUR, action="EXIT", edge=-0.20, vwap=0.30)
        resolve(db, "m1", False)  # holding lost everything
        r = rules(run_exit_backtest(db))
        [o] = r["pmbot"].outcomes
        assert (o.exit_price, o.exit_shares) == (0.70, 100)
        assert o.pnl == pytest.approx(100 * (0.70 - 0.40))
        assert o.vs_hold == pytest.approx(100 * 0.70)
        assert (r["pmbot"].helped, r["pmbot"].hurt) == (1, 0)

    def test_exit_that_hurt(self) -> None:
        db = create_db(":memory:")
        observe(db, "m1", at=NOW - 8 * HOUR, action="EXIT", edge=-0.08, vwap=0.55)
        resolve(db, "m1", True)
        r = rules(run_exit_backtest(db))["pmbot"]
        assert r.vs_hold == pytest.approx(100 * (0.55 - 1.0)) and (
            r.helped,
            r.hurt,
        ) == (0, 1)

    def test_thin_bids_sell_part_and_hold_the_rest(self) -> None:
        db = create_db(":memory:")
        observe(
            db,
            "m1",
            at=NOW - 8 * HOUR,
            action="EXIT",
            edge=-0.08,
            vwap=0.60,
            liquidatable=40,
        )
        resolve(db, "m1", True)
        [o] = rules(run_exit_backtest(db))["pmbot"].outcomes
        assert o.exit_shares == 40
        assert o.pnl == pytest.approx(40 * 0.60 + 60 * 1.0 - 100 * 0.40)

    def test_edge_rules_skip_observations_without_an_edge(self) -> None:
        db = create_db(":memory:")
        observe(
            db,
            "m1",
            at=NOW - 9 * HOUR,
            action="REFRESH",
            edge=None,
            edge_low=None,
            vwap=0.30,
        )
        observe(
            db,
            "m1",
            at=NOW - 8 * HOUR,
            action="REASSESS",
            edge=-0.01,
            edge_low=-0.06,
            vwap=0.45,
        )
        observe(
            db,
            "m1",
            at=NOW - 7 * HOUR,
            action="EXIT",
            edge=-0.07,
            edge_low=-0.12,
            vwap=0.41,
        )
        resolve(db, "m1", False)
        r = rules(run_exit_backtest(db))
        price = {
            n: r[n].outcomes[0].exit_price
            for n in ("edge<0", "edge<-5pp", "range-low<0", "pmbot", "pmbot+reassess")
        }
        assert price == {
            "edge<0": 0.45,
            "edge<-5pp": 0.41,
            "range-low<0": 0.45,
            "pmbot": 0.41,
            "pmbot+reassess": 0.45,
        }

    def test_no_bids_cannot_exit(self) -> None:
        db = create_db(":memory:")
        observe(
            db,
            "m1",
            at=NOW - 8 * HOUR,
            action="EXIT",
            edge=-0.08,
            vwap=None,
            liquidatable=0,
        )
        resolve(db, "m1", False)
        assert rules(run_exit_backtest(db))["pmbot"].exits == 0

    def test_first_observed_position_is_replayed(self) -> None:
        db = create_db(":memory:")
        observe(db, "m1", at=NOW - 9 * HOUR, shares=100)
        observe(
            db, "m1", at=NOW - 8 * HOUR, shares=30, action="EXIT", edge=-0.1, vwap=0.6
        )
        resolve(db, "m1", False)
        [o] = rules(run_exit_backtest(db))["pmbot"].outcomes
        assert o.position.shares == 100 and o.exit_shares == 30
        assert o.pnl == pytest.approx(30 * 0.6 - 100 * 0.40)

    def test_no_side_pays_when_no_wins(self) -> None:
        db = create_db(":memory:")
        observe(db, "m1", at=NOW - 8 * HOUR, side="no", entry=0.30)
        resolve(db, "m1", False)
        assert rules(run_exit_backtest(db))["hold"].pnl == pytest.approx(100 * 0.70)

    def test_rules_list(self) -> None:
        assert [r.name for r in RULES] == [
            "hold",
            "pmbot",
            "pmbot+reassess",
            "edge<0",
            "edge<-5pp",
            "range-low<0",
        ]


class TestSourcesAndData:
    def test_sources_are_never_pooled(self) -> None:
        db = create_db(":memory:")
        observe(db, "m1", at=NOW - 8 * HOUR, mode="shadow", pid=7)
        observe(db, "m1", at=NOW - 8 * HOUR, mode="paper", pid=7, shares=10)
        resolve(db, "m1", True)
        bt = run_exit_backtest(db)
        assert [s.source for s in bt.sources] == ["shadow", "paper"]
        assert rules(bt, "paper")["hold"].pnl == pytest.approx(10 * 0.60)
        assert any("Read shadow first" in w for w in bt.warnings)

    def test_exclusions(self) -> None:
        db = create_db(":memory:")
        observe(db, "m1", at=NOW - 8 * HOUR)
        observe(
            db, "m1", at=NOW - HOUR + 60, action="EXIT", edge=-0.5, vwap=0.99
        )  # after the close
        observe(
            db,
            "m1",
            at=NOW - 7 * HOUR,
            pit_ok=False,
            action="EXIT",
            edge=-0.5,
            vwap=0.99,
        )
        store.record_event(
            db,
            store.REVIEW_OBSERVATION,
            "m1",
            {"mode": "paper", "position_id": None, "market_id": "m1"},
        )
        observe(db, "m1", at=NOW - 7 * HOUR, pid=2, shares=0)
        resolve(db, "m1", False)
        positions, excluded = load_positions(db)
        assert [len(p.observations) for p in positions] == [1]
        assert excluded == {
            "made after the market closed": 1,
            "data after the observation": 1,
            "not linked to a position": 1,
            "no shares or entry price": 1,
        }
        assert rules(run_exit_backtest(db))["pmbot"].exits == 0

    def test_unresolved_positions_are_left_out(self) -> None:
        db = create_db(":memory:")
        observe(db, "m1", at=NOW - 8 * HOUR)
        bt = run_exit_backtest(db)
        [s] = bt.sources
        assert (s.positions, s.open_positions) == (0, 1)
        assert any("not resolved yet" in w for w in bt.warnings)

    def test_bootstrap_ci_is_reproducible(self) -> None:
        db = create_db(":memory:")
        for i in range(30):
            m = f"m{i}"
            observe(db, m, at=NOW - 8 * HOUR, pid=i, action="EXIT", edge=-0.1, vwap=0.5)
            resolve(db, m, i % 2 == 0)
        a, b = (
            rules(run_exit_backtest(db))["pmbot"],
            rules(run_exit_backtest(db))["pmbot"],
        )
        assert a.ci == b.ci and a.ci is not None and a.ci[0] <= a.vs_hold <= a.ci[1]
        assert rules(run_exit_backtest(db))["hold"].ci is None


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
        observe(db, "m1", at=NOW - 8 * HOUR, action="EXIT", edge=-0.08, vwap=0.70)
        resolve(db, "m1", False)
        out = tmp_path / "x.csv"
        res = handle_backtest(
            parse_args(["backtest", "--mode", "exits", "--export", str(out)]), db
        )
        assert (
            "Exit backtest — last 180 days" in res.human
            and "shadow: 1 resolved position(s)" in res.human
        )
        assert (
            "range-low<0" in res.human and "Could not refresh resolutions" in res.human
        )
        rows = list(csv.DictReader(out.open()))
        assert len(rows) == len(RULES)
        pm = next(r for r in rows if r["rule"] == "pmbot")
        assert (pm["exit_price"], pm["outcome"], pm["vs_hold"]) == ("0.7", "NO", "70.0")

    def test_empty(self) -> None:
        from pmbot.commands.misc import handle_backtest

        res = handle_backtest(
            parse_args(["backtest", "--mode", "exits"]), create_db(":memory:")
        )
        assert "No recorded review observations yet" in res.human
