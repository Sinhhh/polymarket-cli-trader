"""Intervals and sample sizes count events, not markets (roadmap v0.11.1 §8.1)."""

from __future__ import annotations

import random
from concurrent.futures import ProcessPoolExecutor
from typing import Any

import pytest

from conftest import make_market
from pmbot.commands.misc import render_forecast_evaluation
from pmbot.commands.run import data_progress
from pmbot.db import create_db
from pmbot.eval import settle
from pmbot.eval.ab import MIN_SAMPLE, Pair, _diff, evaluate_ab, paired_interval
from pmbot.eval.exits import run_exit_backtest
from pmbot.eval.forecast import cluster_interval, evaluate_forecasts, load_forecasts
from test_exit_backtest import observe
from test_exit_backtest import resolve as resolve_exit
from test_forecast_eval import DAY, NOW, add_report, rec, resolve

TRUE_DIFFERENCE = -0.007432  # §11 test 29, by numerical integration


def forecasts(db: Any, events: int, per_event: int) -> None:
    for i in range(events * per_event):
        rid = add_report(db, f"m{i}", 0.7, created=NOW - 10 * DAY)
        db.execute(
            "UPDATE research_reports SET event_id = ? WHERE id = ?",
            (f"e{i // per_event}", rid),
        )
        resolve(db, f"m{i}", (i // per_event) % 3 > 0, NOW - DAY)


@pytest.fixture
def db() -> Any:
    return create_db(":memory:")


class TestForecasts:
    def test_many_markets_of_few_events_give_no_interval(self, db: Any) -> None:
        forecasts(db, 29, 4)
        ev = evaluate_forecasts(db, days=180)
        first = ev.metrics[0]
        assert (first.markets, first.events) == (116, 29)
        assert first.brier_model_ci is None and first.skill_ci is None
        assert any("29 resolved event(s)" in w for w in ev.warnings)
        text = render_forecast_evaluation(ev)
        assert "Events" in text and "116 market(s) in 29 event(s)" in text

    def test_thirty_events_give_one(self, db: Any) -> None:
        forecasts(db, 30, 2)
        ev = evaluate_forecasts(db, days=180)
        assert ev.metrics[0].brier_model_ci is not None
        assert not any("too few" in w for w in ev.warnings)

    def test_a_market_without_an_event_stands_alone(self, db: Any) -> None:
        for i in range(30):
            add_report(db, f"m{i}", 0.7, created=NOW - 10 * DAY)
            resolve(db, f"m{i}", i % 3 > 0, NOW - DAY)
        assert evaluate_forecasts(db, days=180).metrics[0].events == 30

    def test_what_the_ledger_knows_fills_older_reports(self, db: Any) -> None:
        add_report(db, "a", 0.7, created=NOW - 10 * DAY)
        rid = add_report(db, "a", 0.7, created=NOW - 9 * DAY)
        db.execute("UPDATE research_reports SET event_id = 'e' WHERE id = ?", (rid,))
        assert [r.event_id for r in load_forecasts(db)] == ["e", "e"]

    def test_new_reports_and_forecast_events_carry_it(self, db: Any) -> None:
        from pmbot.history.store import FORECAST, events
        from pmbot.research import store_research
        from test_history import output

        provider: Any = type("P", (), {"name": "fake", "model": "m"})()
        m = make_market(event_id="77")
        store_research(db, m, provider, output(), 0.5)
        assert db.execute("SELECT event_id FROM research_reports").fetchone()[0] == "77"
        assert events(db, FORECAST)[0]["payload"]["event_id"] == "77"

    def test_settlement_fills_older_reports_at_no_extra_call(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        add_report(db, "501", 0.7, created=NOW - 10 * DAY)
        calls = []

        def fetch(ids: list[str]) -> list[Any]:
            calls.append(ids)
            return [make_market(id="501", closed=True, event_id="77")]

        monkeypatch.setattr(settle, "_fetch_closed", fetch)
        settle.sync_settlements(db)
        assert db.execute("SELECT event_id FROM research_reports").fetchone()[0] == "77"
        assert calls == [["501"]]

    def test_run_status_counts_events(self, db: Any) -> None:
        forecasts(db, 5, 4)
        p = data_progress(db)
        assert (p.resolved_events, p.resolved_markets) == (5, 20)


class TestExits:
    def test_positions_of_one_event_are_one_observation(self, db: Any) -> None:
        for i in range(60):
            observe(db, f"m{i}", pid=i + 1, at=NOW - 5 * 3600, action="EXIT")
            resolve_exit(db, f"m{i}", i % 2 == 0)
            add = add_report(db, f"m{i}", 0.7, created=NOW - 10 * DAY)
            db.execute(
                "UPDATE research_reports SET event_id = ? WHERE id = ?",
                (f"e{i // 3}", add),
            )
        bt = run_exit_backtest(db)
        (s,) = bt.sources
        assert (s.positions, s.events) == (60, 20)
        assert all(r.ci is None for r in s.results)
        assert any("20 resolved event(s)" in w for w in bt.warnings)


def pair(i: int, p: float, k: float, y: int, event: str | None) -> Pair:
    """`p` as the roles arm and `k` as the single one: d = (p-y)² - (k-y)²."""
    arms = {
        "single": rec(k, y, f"m{i}", event_id=event),
        "roles": rec(p, y, f"m{i}", event_id=event),
    }
    return Pair(i, f"m{i}", None, 0, None, **arms, status="scored")


def clip(v: float) -> float:
    return min(0.99, max(0.01, v))


def dataset(rng: random.Random, *, shared: bool, by_event: bool) -> list[Pair]:
    out = []
    for e in range(60):
        for j in range(4):
            if j == 0 or not shared:
                q = rng.uniform(0.2, 0.8)
                y = int(rng.random() < q)
                p, k = clip(q + rng.gauss(0, 0.05)), clip(q + rng.gauss(0, 0.10))
            out.append(pair(e * 4 + j, p, k, y, f"e{e}" if by_event else None))
    return out


def covered(job: tuple[int, bool, bool]) -> int:
    seed, shared, by_event = job
    rng = random.Random(seed)
    n = 0
    for _ in range(250):
        ci = _diff(dataset(rng, shared=shared, by_event=by_event), Pair.brier_diff).ci
        assert ci is not None
        n += ci[0] <= TRUE_DIFFERENCE <= ci[1]
    return n


class TestCoverage:
    """1,000 datasets of 60 events with 4 markets each, seeds 0 to 3."""

    @pytest.fixture(scope="class")
    @classmethod
    def rates(cls) -> dict[tuple[bool, bool], float]:
        kinds = [(True, True), (True, False), (False, True)]
        jobs = [(seed, *k) for k in kinds for seed in range(4)]
        with ProcessPoolExecutor(4) as pool:
            hits = list(pool.map(covered, jobs))
        return {
            k: sum(h for h, j in zip(hits, jobs, strict=True) if j[1:] == k) / 1000
            for k in kinds
        }

    def test_clustered_by_event_it_covers(self, rates: Any) -> None:
        assert 0.90 <= rates[True, True] <= 0.97

    def test_clustered_by_market_it_does_not(self, rates: Any) -> None:
        assert rates[True, False] < 0.75

    def test_independent_markets_are_still_covered(self, rates: Any) -> None:
        assert 0.90 <= rates[False, True] <= 0.97

    def test_the_forecast_and_ab_intervals_are_the_same(self) -> None:
        pairs = dataset(random.Random(9), shared=True, by_event=True)
        diff = {p.market_id: p.brier_diff() for p in pairs}
        recs = [p.roles for p in pairs if p.roles]
        assert paired_interval(pairs, Pair.brier_diff) == cluster_interval(
            recs, lambda r: diff[r.market_id]
        )

    def test_below_thirty_events_there_is_no_interval(self) -> None:
        pairs = dataset(random.Random(9), shared=True, by_event=True)
        assert paired_interval(pairs[: 29 * 4], Pair.brier_diff) is None
        assert paired_interval(pairs[: 30 * 4], Pair.brier_diff) is not None
        d = _diff(pairs[: 29 * 4], Pair.brier_diff)
        assert (d.n, d.events, d.ci) == (116, 29, None) and MIN_SAMPLE == 30


def test_status_shows_current_and_older_pairs_apart(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pmbot.commands.run import _progress_lines
    from pmbot.eval import ab

    pairs = [pair(1, 0.6, 0.6, 1, None), pair(2, 0.6, 0.6, 1, None)]
    for x, h in zip(pairs, ("now", "old"), strict=True):
        assert x.single and x.roles
        x.single.hash_key, x.roles.hash_key = (h,), (h, h, h, h)
        x.roles.research_mode = "roles"
    monkeypatch.setattr(ab, "build_pairs", lambda _: pairs)
    monkeypatch.setattr(ab, "current_hashes", lambda: ("now",) * 5)
    p = data_progress(db)
    assert (p.ab_pairs, p.ab_scored, p.ab_older) == (1, 1, 1)
    assert "1 older pair(s) under other prompts, history only" in "".join(
        _progress_lines(p)
    )
    assert evaluate_ab(db, days=180).other_hashes
