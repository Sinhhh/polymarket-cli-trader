"""Forecast evaluation (Backtesting Phase 1A) and the signals backtest fixes."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any

import pytest

from pmbot.cli.json_out import to_jsonable
from pmbot.cli.parse_args import ArgError, parse_args
from pmbot.db import create_db, now_sec
from pmbot.db.repo import insert_edge, mark_edges_resolved
from pmbot.eval.backtest import run_backtest
from pmbot.eval.brier import Forecast, brier_score, log_loss
from pmbot.eval.forecast import (
    ForecastRecord,
    calibration_table,
    cluster_bootstrap,
    evaluate_forecasts,
    load_forecasts,
)
from pmbot.history import store

DAY = 86_400
NOW = now_sec()


def iso(ts: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).isoformat()


def add_report(
    db: Any,
    market_id: str,
    p: float,
    *,
    created: int,
    market_prob_at: float | None = 0.5,
    low: float | None = None,
    high: float | None = None,
    category: str = "Sports",
    end: int | None = None,
    confidence: str = "moderate",
    grade: str = "B",
    model: str = "m1",
    event: bool = True,
) -> int:
    raw = {"probability_yes": p, "probability_low": low, "probability_high": high}
    cur = db.execute(
        """INSERT INTO research_reports (market_id, slug, question, provider, model, model_prob, confidence,
             evidence_grade, market_prob_at, raw_json, created_at, expires_at)
           VALUES (?, ?, ?, 'fake', ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            market_id,
            market_id,
            market_id,
            model,
            p,
            confidence,
            grade,
            market_prob_at,
            json.dumps(raw),
            created,
            created + DAY,
        ),
    )
    rid = int(cur.lastrowid or 0)
    end = end if end is not None else NOW + 30 * DAY
    if event:
        store.record_event(
            db,
            store.FORECAST,
            market_id,
            {"report_id": rid, "category": category, "end_date": iso(end)},
        )
    else:  # legacy report: metadata only in edge history
        edge(db, market_id, p, 0.5, created, report_id=rid, category=category, end=end)
    return rid


def edge(
    db: Any,
    mid: str,
    model: float,
    mkt: float,
    ts: int,
    *,
    report_id: int | None = None,
    category: str = "Sports",
    end: int | None = None,
) -> None:
    insert_edge(
        db,
        {
            "market_id": mid,
            "slug": mid,
            "question": mid,
            "category": category,
            "end_date": iso(end) if end else None,
            "timestamp": ts,
            "model_prob": model,
            "market_prob": mkt,
            "edge": model - mkt,
            "confidence": "high",
            "report_id": report_id,
        },
    )


def resolve(db: Any, mid: str, yes: bool, closed: int) -> None:
    store.record_event(
        db,
        store.RESOLUTION,
        mid,
        {
            "yes_won": yes,
            "outcome": "YES" if yes else "NO",
            "closed_ts": closed,
            "observed_at": closed + 3600,
            "verification": "verified",
        },
    )


def rec(
    p: float, outcome: int | None, market: str = "a", **over: Any
) -> ForecastRecord:
    base: dict[str, Any] = {
        "report_id": 1,
        "market_id": market,
        "slug": market,
        "created_at": NOW,
        "p": p,
        "p_low": None,
        "p_high": None,
        "provider": "fake",
        "model": "m",
        "confidence": "moderate",
        "evidence_grade": "B",
        "category": "X",
        "end_ts": None,
        "market_prob_at": 0.5,
        "outcome": outcome,
        "closed_ts": None,
        "resolution_observed_at": None,
        "resolution_source": "event",
        "status": "resolved",
    }
    base.update(over)
    return ForecastRecord(**base)


class TestMetrics:
    def test_log_loss_correct_incorrect_and_confident(self) -> None:
        assert log_loss([Forecast(0.9, 1)]) == pytest.approx(-math.log(0.9))
        assert log_loss([Forecast(0.9, 0)]) == pytest.approx(-math.log(0.1))
        # A certain forecast that was wrong is clipped, not infinite.
        assert log_loss([Forecast(1.0, 0)]) == pytest.approx(-math.log(1e-6))
        assert log_loss([Forecast(0.0, 0), Forecast(1.0, 1)]) == pytest.approx(
            -math.log(1 - 1e-6)
        )
        assert log_loss([]) is None

    def test_clipping_does_not_mutate_forecasts(self) -> None:
        fs = [Forecast(1.0, 0), Forecast(0.0, 1)]
        log_loss(fs)
        assert [f.p for f in fs] == [1.0, 0.0]

    def test_brier_at_boundaries(self) -> None:
        assert brier_score([Forecast(1.0, 1), Forecast(0.0, 0)]) == 0
        assert brier_score([Forecast(1.0, 0)]) == 1
        assert brier_score([]) is None

    def test_calibration_bins(self) -> None:
        recs = [
            rec(0.15, 0, "a"),
            rec(0.15, 1, "b"),
            rec(1.0, 1, "c"),
            rec(0.0, 0, "d"),
        ]
        table = calibration_table(recs)
        assert [(b.lo, b.n) for b in table] == [(0.0, 1), (0.1, 2), (0.9, 1)]
        mid = table[1]
        assert (
            mid.markets == 2
            and mid.observed_rate == 0.5
            and mid.abs_error == pytest.approx(0.35)
        )
        assert mid.low_n and mid.observed_ci is not None
        assert calibration_table([]) == []

    def test_bootstrap_is_reproducible_and_needs_two_markets(self) -> None:
        recs = [rec(0.7, 1, "a"), rec(0.6, 0, "b"), rec(0.8, 1, "c"), rec(0.4, 0, "c")]

        def stat(s: list[ForecastRecord]) -> float | None:
            return brier_score([Forecast(r.p, r.outcome or 0) for r in s])

        assert cluster_bootstrap(recs, stat) == cluster_bootstrap(recs, stat)
        assert cluster_bootstrap([rec(0.7, 1, "a"), rec(0.6, 0, "a")], stat) is None


class TestDataset:
    def test_empty_dataset(self) -> None:
        ev = evaluate_forecasts(create_db(":memory:"), days=180)
        assert ev.overview.total_forecasts == 0
        assert all(
            m.n == 0 and m.brier_model is None and m.log_loss_model is None
            for m in ev.metrics
        )
        assert ev.calibration == [] and ev.ranges.with_range == 0
        assert any("too few" in w for w in ev.warnings)

    def test_unresolved_forecasts_are_reported_not_scored(self) -> None:
        db = create_db(":memory:")
        add_report(db, "a", 0.7, created=NOW - DAY)
        ev = evaluate_forecasts(db, days=30)
        assert ev.overview.unresolved == 1 and ev.overview.resolved == 0
        assert ev.metrics[0].n == 0

    def test_forecast_after_resolution_is_never_scored(self) -> None:
        db = create_db(":memory:")
        add_report(db, "a", 0.9, created=NOW - DAY)  # made after the close below
        resolve(db, "a", True, closed=NOW - 2 * DAY)
        [r] = load_forecasts(db)
        assert r.status == "after_resolution"
        ev = evaluate_forecasts(db, days=30)
        assert ev.overview.excluded_after_resolution == 1 and ev.metrics[0].n == 0

    def test_forecast_after_scheduled_end_is_set_apart(self) -> None:
        db = create_db(":memory:")
        add_report(db, "a", 0.9, created=NOW - DAY, end=NOW - 2 * DAY)  # in-play
        resolve(db, "a", True, closed=NOW - 3600)
        [r] = load_forecasts(db)
        assert r.status == "post_scheduled_end"
        ev = evaluate_forecasts(db, days=30)
        assert ev.overview.excluded_post_scheduled_end == 1
        assert any("scheduled end" in w for w in ev.warnings)

    def test_reused_report_counts_once(self) -> None:
        db = create_db(":memory:")
        rid = add_report(db, "a", 0.7, created=NOW - 5 * DAY)
        for i in range(3):  # analyze/scan re-marks of the same report
            edge(db, "a", 0.7, 0.4 + i / 10, NOW - 4 * DAY + i, report_id=rid)
        resolve(db, "a", True, closed=NOW - DAY)
        ev = evaluate_forecasts(db, days=30)
        assert ev.overview.total_forecasts == 1
        assert [m.n for m in ev.metrics] == [1, 1, 1]

    def test_cohorts_first_latest_all(self) -> None:
        db = create_db(":memory:")
        add_report(db, "a", 0.6, created=NOW - 9 * DAY)
        add_report(db, "a", 0.9, created=NOW - 5 * DAY)
        add_report(db, "a", 0.95, created=NOW - DAY)  # after the close → excluded
        add_report(db, "b", 0.2, created=NOW - 8 * DAY)
        resolve(db, "a", True, closed=NOW - 2 * DAY)
        resolve(db, "b", False, closed=NOW - 2 * DAY)
        m = {x.cohort: x for x in evaluate_forecasts(db, days=30).metrics}
        assert (m["first"].n, m["latest"].n, m["all"].n) == (2, 2, 3)
        assert m["all"].markets == 2
        assert m["first"].brier_model == pytest.approx((0.4**2 + 0.2**2) / 2)
        assert m["latest"].brier_model == pytest.approx((0.1**2 + 0.2**2) / 2)

    def test_market_baseline_is_the_price_at_forecast_time(self) -> None:
        db = create_db(":memory:")
        rid = add_report(db, "a", 0.7, created=NOW - 5 * DAY, market_prob_at=0.4)
        edge(
            db, "a", 0.7, 0.95, NOW - DAY, report_id=rid
        )  # a later price, must not be used
        resolve(db, "a", True, closed=NOW - 3600)
        first = evaluate_forecasts(db, days=30).metrics[0]
        assert first.brier_market == pytest.approx(0.6**2)
        assert first.brier_model_paired == pytest.approx(0.3**2)
        assert first.skill == pytest.approx(1 - 0.09 / 0.36)

    def test_missing_baseline_is_excluded_from_the_pair_and_counted(self) -> None:
        db = create_db(":memory:")
        add_report(db, "a", 0.7, created=NOW - 5 * DAY, market_prob_at=None)
        add_report(db, "b", 0.3, created=NOW - 5 * DAY)
        resolve(db, "a", True, closed=NOW - DAY)
        resolve(db, "b", False, closed=NOW - DAY)
        ev = evaluate_forecasts(db, days=30)
        first = ev.metrics[0]
        assert first.n == 2 and first.n_paired == 1 and first.excluded_no_baseline == 1
        assert first.brier_model_paired == pytest.approx(0.09)
        assert ev.overview.without_market_baseline == 1

    def test_legacy_labels_use_observation_time_as_cutoff(self) -> None:
        db = create_db(":memory:")
        add_report(db, "a", 0.7, created=NOW - 5 * DAY, event=False)
        mark_edges_resolved(db, "a", True)  # resolved_at = the clock now, not NOW
        # after pmbot saw it: relative to the real resolution time, since NOW was
        # taken at import and a slow run can pass NOW + 10 s before this line
        add_report(db, "a", 0.8, created=now_sec() + 10, event=False)
        a, b = load_forecasts(db)
        assert (
            a.status == "resolved"
            and a.resolution_source == "legacy_label"
            and a.category == "Sports"
        )
        assert b.status == "after_resolution"
        ev = evaluate_forecasts(db, days=30)
        assert ev.overview.legacy_outcome_labels == 1

    def test_breakdowns_report_sample_sizes(self) -> None:
        db = create_db(":memory:")
        add_report(
            db,
            "a",
            0.7,
            created=NOW - 5 * DAY,
            category="Sports",
            confidence="high",
            grade="A",
        )
        add_report(
            db,
            "b",
            0.3,
            created=NOW - 5 * DAY,
            category="Politics",
            confidence="low",
            grade="D",
            model="m2",
        )
        resolve(db, "a", True, closed=NOW - DAY)
        resolve(db, "b", True, closed=NOW - DAY)
        ev = evaluate_forecasts(db, days=30)
        dims = {(b.dimension, b.key): b for b in ev.breakdowns}
        for key in [
            ("category", "Sports"),
            ("confidence", "low"),
            ("evidence_grade", "D"),
            ("model", "m2"),
            ("provider", "fake"),
            ("horizon", ">30d"),
        ]:
            assert key in dims and dims[key].n >= 1 and dims[key].low_n
        assert dims[("provider", "fake")].n == 2

    def test_range_diagnostics_are_aggregate(self) -> None:
        db = create_db(":memory:")
        for i, yes in enumerate([True, False, True, True]):
            add_report(db, f"m{i}", 0.6, created=NOW - 5 * DAY, low=0.5, high=0.7)
            resolve(db, f"m{i}", yes, closed=NOW - DAY)
        add_report(db, "legacy", 0.6, created=NOW - 5 * DAY)
        resolve(db, "legacy", True, closed=NOW - DAY)
        rg = evaluate_forecasts(db, days=30).ranges
        assert rg.with_range == 4 and rg.without_range == 1
        assert rg.mean_width == pytest.approx(0.2)
        [c] = rg.cohorts
        assert c.width == "10–20pp" and c.n == 4
        assert (c.mean_low, c.mean_high, c.observed_rate) == pytest.approx(
            (0.5, 0.7, 0.75)
        )
        assert c.observed_within_mean_range is False and c.low_n
        assert "not a coverage rate" in rg.note


def test_warns_when_skill_is_indistinguishable_from_zero() -> None:
    db = create_db(":memory:")
    for i, yes in enumerate([True, False, True]):
        add_report(db, f"m{i}", 0.6, created=NOW - 5 * DAY, market_prob_at=0.6)
        resolve(db, f"m{i}", yes, closed=NOW - DAY)
    ev = evaluate_forecasts(db, days=30)
    assert ev.metrics[0].skill == 0
    assert any("not distinguishable from zero" in w for w in ev.warnings)


class TestCommand:
    def seed(self) -> Any:
        db = create_db(":memory:")
        add_report(db, "a", 0.7, created=NOW - 5 * DAY, low=0.6, high=0.8)
        add_report(db, "b", 0.4, created=NOW - 5 * DAY)
        resolve(db, "a", True, closed=NOW - DAY)
        return db

    @pytest.fixture(autouse=True)
    def offline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pmbot.commands import misc

        def boom(db: Any) -> Any:
            raise ConnectionError("offline")

        monkeypatch.setattr(misc, "sync_settlements", boom)

    def test_text_json_and_csv(self, tmp_path: Path) -> None:
        from pmbot.commands.misc import handle_backtest

        out = tmp_path / "f.csv"
        res = handle_backtest(
            parse_args(
                ["backtest", "--mode", "forecast", "--days", "30", "--export", str(out)]
            ),
            self.seed(),
        )
        text = res.human
        assert (
            "Forecast evaluation" in text
            and "Calibration" in text
            and "not trading performance" in text
        )
        assert "Could not refresh resolutions" in text  # offline is said, not hidden
        data = to_jsonable(res.data)
        assert (
            data["overview"]["total_forecasts"] == 2
            and data["overview"]["resolved"] == 1
        )
        assert {m["cohort"] for m in data["metrics"]} == {"first", "latest", "all"}
        rows = list(csv.DictReader(out.read_text().splitlines()))
        assert [r["status"] for r in rows] == ["resolved", "unresolved"]
        assert rows[0]["p_low"] == "0.6" and rows[1]["outcome"] == ""

    def test_parser(self) -> None:
        assert parse_args(["backtest", "--mode", "forecast"]).mode == "forecast"
        assert parse_args(["backtest"]).mode is None
        assert parse_args(["backtest", "--mode", "KELLY"]).mode == "kelly"
        assert parse_args(["backtest", "--mode", "exits"]).mode == "exits"
        assert parse_args(["backtest", "--mode", "ab"]).mode == "ab"
        with pytest.raises(ArgError, match="signals, forecast, kelly, exits or ab"):
            parse_args(["backtest", "--mode", "bogus"])


class TestSignalsBacktestFixes:
    def test_open_signals_are_not_realized_pnl(self) -> None:
        db = create_db(":memory:")
        t = NOW - 3600
        edge(db, "a", 0.8, 0.5, t)
        edge(db, "b", 0.8, 0.5, t)
        mark_edges_resolved(db, "a", True)
        r = run_backtest(
            db,
            days=1,
            min_edge=0.05,
            min_price=0.05,
            max_price=0.95,
            current_prices={"b": 0.6},
        )
        assert r.flat_bet_pnl == pytest.approx(0.5)  # resolved only
        assert r.mtm_pnl == pytest.approx(0.1) and r.mtm_signals == 1
        assert r.flat_bet_roi == pytest.approx(1.0)

    def test_edges_after_the_close_are_excluded(self) -> None:
        db = create_db(":memory:")
        t = NOW - 3600
        edge(db, "a", 0.2, 0.5, t)  # after the close: knew the answer
        mark_edges_resolved(db, "a", True)
        r = run_backtest(
            db,
            days=1,
            min_edge=0.05,
            min_price=0.05,
            max_price=0.95,
            resolution_times={"a": t - 60},
        )
        assert r.markets == 0 and r.excluded_after_resolution == 1
