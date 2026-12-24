"""v0.8.0 forecast memory: point-in-time recall over pmbot's own forecasts.

The acceptance test of docs/references/tradememory-protocol.md: an outcome
observed after the replay time never reaches recall, including through
categories and aggregates."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from conftest import make_market
from pmbot.cli.parse_args import ArgError, parse_args
from pmbot.commands import memory as memory_cmd
from pmbot.db import create_db
from pmbot.history import store
from pmbot.memory.recall import recall
from test_forecast_eval import DAY, NOW, add_report

T = NOW - 100 * DAY  # the replay time used below


def resolve(db: Any, mid: str, yes: bool, *, closed: int, observed: int) -> None:
    store.record_event(
        db,
        store.RESOLUTION,
        mid,
        {
            "yes_won": yes,
            "outcome": "YES" if yes else "NO",
            "closed_ts": closed,
            "observed_at": observed,
            "verification": "verified",
        },
    )


def forecast(
    db: Any,
    mid: str,
    p: float,
    yes: bool,
    *,
    made: int,
    observed: int,
    category: str = "Sports",
    market: float | None = 0.5,
) -> int:
    rid = add_report(
        db,
        mid,
        p,
        created=made,
        market_prob_at=market,
        category=category,
        end=observed - 2 * 3600,
    )
    resolve(db, mid, yes, closed=observed - 3600, observed=observed)
    return rid


@pytest.fixture
def db() -> Any:
    d = create_db(":memory:")
    forecast(d, "a", 0.8, True, made=T - 30 * DAY, observed=T - 20 * DAY)
    forecast(d, "b", 0.7, False, made=T - 20 * DAY, observed=T - 10 * DAY)
    forecast(
        d, "c", 0.4, False, made=T - 10 * DAY, observed=T - 1 * DAY, category="Politics"
    )
    return d


def snapshot(r: Any) -> Any:
    return (dataclasses.asdict(r.stats), [dataclasses.asdict(e) for e in r.examples])


class TestPointInTime:
    def test_known_forecasts_and_their_scores(self, db: Any) -> None:
        r = recall(db, as_of=T)
        assert r.stats.n == 3
        assert r.stats.brier == pytest.approx(((0.8 - 1) ** 2 + 0.7**2 + 0.4**2) / 3)
        assert r.stats.market_brier == pytest.approx(0.25)
        assert r.stats.bias == pytest.approx(((0.8 - 1) + 0.7 + 0.4) / 3)
        assert [e.market_id for e in r.examples] == ["c", "b", "a"]  # most recent first
        assert r.examples[0].weight > r.examples[-1].weight

    def test_an_outcome_observed_after_as_of_never_reaches_recall(
        self, db: Any
    ) -> None:
        before = {
            cat: snapshot(recall(db, as_of=T, category=cat))
            for cat in (None, "Sports", "Politics")
        }
        # made before T, closed before T, but pmbot observed the outcome only after T
        forecast(db, "late", 0.95, False, made=T - 5 * DAY, observed=T + 60)
        for cat in (None, "Sports", "Politics"):
            assert snapshot(recall(db, as_of=T, category=cat)) == before[cat]
        assert recall(db, as_of=T + 60).stats.n == 4  # known from then on

    def test_closed_before_but_observed_after_is_not_known(self, db: Any) -> None:
        add_report(
            db, "d", 0.9, created=T - 5 * DAY, category="Sports", end=T - 3 * DAY
        )
        resolve(db, "d", False, closed=T - 2 * DAY, observed=T + DAY)
        assert "d" not in {e.market_id for e in recall(db, as_of=T).examples}

    def test_a_later_forecast_does_not_replace_the_known_one(self, db: Any) -> None:
        # Two forecasts of one market, the second made after T: recall at T must
        # pick the first, not drop the market for its later forecast.
        add_report(
            db, "e", 0.6, created=T - 4 * DAY, category="Sports", end=T + 5 * DAY
        )
        add_report(db, "e", 0.1, created=T + DAY, category="Sports", end=T + 5 * DAY)
        resolve(db, "e", True, closed=T + 6 * DAY, observed=T + 7 * DAY)
        at_later = recall(db, as_of=T + 8 * DAY)
        (e,) = [x for x in at_later.examples if x.market_id == "e"]
        assert e.p == 0.1  # the last made before the close
        assert all(x.market_id != "e" for x in recall(db, as_of=T).examples)

    def test_forecasts_made_after_the_close_are_not_memories(self, db: Any) -> None:
        add_report(
            db, "f", 0.99, created=T - 2 * DAY, category="Sports", end=T - 9 * DAY
        )
        resolve(
            db, "f", True, closed=T - 8 * DAY, observed=T - 7 * DAY
        )  # forecast made after the close
        assert all(x.market_id != "f" for x in recall(db, as_of=T).examples)

    def test_as_of_is_required_and_an_integer(self, db: Any) -> None:
        with pytest.raises(TypeError):
            recall(db)  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            recall(db, as_of=float(T))  # type: ignore[arg-type]


class TestFilters:
    def test_category_is_case_insensitive(self, db: Any) -> None:
        assert recall(db, as_of=T, category="sports").stats.n == 2
        assert recall(db, as_of=T, category="POLITICS").stats.n == 1

    def test_the_market_being_researched_is_left_out(self, db: Any) -> None:
        r = recall(db, as_of=T, exclude_market="a")
        assert r.stats.n == 2 and all(e.market_id != "a" for e in r.examples)

    def test_small_samples_are_called_anecdotes(self, db: Any) -> None:
        assert "anecdotes" in recall(db, as_of=T).warnings[0]


class TestCommand:
    def test_as_of_flag(self) -> None:
        assert parse_args(["memory", "--as-of", "2026-01-02"]).as_of == 1767312000
        assert (
            parse_args(["memory", "--as-of", "2026-01-02T01:00:00Z"]).as_of
            == 1767315600
        )
        assert parse_args(["memory", "--as-of", "1767312000"]).as_of == 1767312000
        with pytest.raises(ArgError):
            parse_args(["memory", "--as-of", "yesterday"])

    def test_render_and_json(self, db: Any) -> None:
        res = memory_cmd.handle_memory(
            parse_args(["memory", "--category", "Sports", "--as-of", str(T)]), db
        )
        assert res.data.stats.n == 2
        assert "Forecast memory — category Sports" in res.human
        assert "too high on YES" in res.human and "Read-only" in res.human

    def test_a_market_argument_uses_its_category_and_excludes_itself(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            memory_cmd,
            "resolve_market",
            lambda ref: make_market(id="a", category="Sports"),
        )
        res = memory_cmd.handle_memory(
            parse_args(["memory", "a", "--as-of", str(T)]), db
        )
        assert res.data.category == "Sports" and res.data.stats.n == 1

    def test_future_as_of_is_refused(self, db: Any) -> None:
        with pytest.raises(ArgError, match="future"):
            memory_cmd.handle_memory(
                parse_args(["memory", "--as-of", str(NOW + 10 * DAY)]), db
            )

    def test_nothing_known(self) -> None:
        res = memory_cmd.handle_memory(parse_args(["memory"]), create_db(":memory:"))
        assert "No resolved forecast" in res.human
