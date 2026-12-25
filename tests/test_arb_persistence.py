"""v0.7.1: repeated arb-scans and how long basket candidates lasted."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import move_home
from pmbot.arb.persistence import Observation, episodes_from, persistence_report
from pmbot.arb.scanner import ArbScanReport
from pmbot.cli.parse_args import ArgError, parse_args
from pmbot.commands import arb_report, arb_scan
from pmbot.db import create_db
from pmbot.history.store import ARB_SCAN, record_event
from pmbot.utils.bot_config import set_bot_setting

T0 = datetime.now(UTC) - timedelta(hours=1)


def obs(sec: float, profit: float | None) -> Observation:
    return Observation(T0.timestamp() + sec, profit, 10.0 if profit else 0.0, None)


def ep(series: list[Observation], *, in_last_scan: bool = True) -> Any:
    return episodes_from(
        series,
        event_id="9",
        slug="ev",
        basket="yes_all",
        last_scan=series[-1].at,
        in_last_scan=in_last_scan,
    )


class TestEpisodes:
    def test_a_run_that_ends(self) -> None:
        (e,) = ep([obs(0, -1), obs(60, 2), obs(120, 3), obs(180, -0.5), obs(240, -1)])
        assert (e.observations, e.lasted_at_least, e.gone_within, e.end) == (
            2,
            60,
            60,
            "gone",
        )
        assert e.max_profit == 3 and e.first_profit == 2

    def test_seen_once_lasted_at_least_zero(self) -> None:
        (e,) = ep([obs(0, 1), obs(60, None)])  # None: no size (fee unknown, no ask)
        assert e.observations == 1 and e.lasted_at_least == 0 and e.gone_within == 60

    def test_two_episodes_and_one_still_open(self) -> None:
        a, b = ep([obs(0, 1), obs(60, 0), obs(120, 1), obs(180, 2)])
        assert a.end == "gone" and b.end == "open" and b.gone_within is None
        assert b.lasted_at_least == 60

    def test_an_event_that_left_the_scan_is_unobserved_not_gone(self) -> None:
        (e,) = ep([obs(0, 1), obs(60, 1)], in_last_scan=False)
        assert e.end == "unobserved" and e.gone_within is None

    def test_zero_profit_is_not_an_edge(self) -> None:
        assert ep([obs(0, 0.0), obs(60, 0.0)]) == []


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


def record_scan(db: Any, sec: float, events: list[dict[str, Any]]) -> None:
    at = (T0 + timedelta(seconds=sec)).isoformat(timespec="seconds")
    assert (
        record_event(
            db, ARB_SCAN, None, {"scanned_at": at, "events": events, "unverified": 0}
        )
        is None
    )


def scanned(eid: str, yes: float | None, no: float | None = None) -> dict[str, Any]:
    def q(p: float | None) -> dict[str, Any]:
        return {
            "profit": p,
            "size": 5.0 if p else 0.0,
            "touch_net_edge": None,
            "cost": None,
        }

    return {
        "event_id": eid,
        "slug": f"ev{eid}",
        "verification": "structural",
        "yes_all": q(yes),
        "no_all": q(no),
    }


class TestReport:
    def test_from_recorded_scans(self, home: Path) -> None:
        db = create_db(":memory:")
        record_scan(db, 0, [scanned("1", -1), scanned("2", 0.5)])
        record_scan(db, 60, [scanned("1", 2), scanned("2", 0.6)])
        record_scan(db, 120, [scanned("1", -1)])  # event 2 left the scanned set
        r = persistence_report(db, days=1)
        assert (r.scans, r.median_interval, r.events_observed) == (3, 60, 2)
        assert r.observations == 10  # 5 event observations × 2 baskets
        by = {(e.event_id, e.basket): e for e in r.episodes}
        assert set(by) == {("1", "yes_all"), ("2", "yes_all")}
        assert (
            by[("1", "yes_all")].end == "gone"
            and by[("1", "yes_all")].gone_within == 60
        )
        assert (
            by[("2", "yes_all")].end == "unobserved"
            and by[("2", "yes_all")].lasted_at_least == 60
        )
        assert r.seen_once == 1 and r.median_lasted == 30
        assert any("Only 3 scans" in w for w in r.warnings)

    def test_no_scans(self, home: Path) -> None:
        r = persistence_report(create_db(":memory:"), days=1)
        assert r.scans == 0 and "arb-scan --interval" in r.warnings[0]
        assert "0 arb-scans" in arb_report.render_arb_report(r)

    def test_render(self, home: Path) -> None:
        db = create_db(":memory:")
        record_scan(db, 0, [scanned("1", 1.5)])
        record_scan(db, 90, [scanned("1", -1)])
        text = arb_report.render_arb_report(persistence_report(db, days=1))
        assert "every 90s (median)" in text and "ev1" in text and "YES on all" in text
        assert "never a fill" in text

    def test_days_must_be_positive(self, home: Path) -> None:
        with pytest.raises(ArgError):
            arb_report.handle_arb_report(
                parse_args(["arb-report", "--days", "-1"]), create_db(":memory:")
            )


def empty_report() -> ArbScanReport:
    return ArbScanReport(
        scanned_at="2026-12-23T00:00:00+00:00",
        events_checked=0,
        neg_risk_events=0,
        structural=0,
        monitor=0,
    )


class TestRepeatedScans:
    def run(
        self, monkeypatch: pytest.MonkeyPatch, argv: list[str], results: list[Any]
    ) -> int:
        stop = threading.Event()
        calls = 0

        def fake(db: Any, **_: Any) -> ArbScanReport:
            nonlocal calls
            calls += 1
            if calls >= len(results):
                stop.set()
            r = results[calls - 1]
            if isinstance(r, Exception):
                raise r
            return r  # type: ignore[no-any-return]

        monkeypatch.setattr(arb_scan, "run_arb_scan", fake)
        monkeypatch.setattr(stop, "wait", lambda s: None)
        assert (
            arb_scan.handle_arb_scan(parse_args(argv), create_db(":memory:"), stop)
            is None
        )
        return calls

    def test_streams_one_object_per_scan_and_survives_a_failed_scan(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        n = self.run(
            monkeypatch,
            ["arb-scan", "--interval", "30", "--json"],
            [empty_report(), TimeoutError("slow"), empty_report()],
        )
        assert n == 3
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
        assert [x["type"] for x in lines] == ["arb_scan", "arb_scan_error", "arb_scan"]
        assert "TimeoutError" in lines[1]["error"]

    def test_interval_bounds_and_history(self, home: Path) -> None:
        db = create_db(":memory:")
        with pytest.raises(ArgError, match="at least 30"):
            arb_scan.handle_arb_scan(parse_args(["arb-scan", "--interval", "5"]), db)
        set_bot_setting("history.enabled", False)
        with pytest.raises(ArgError, match="history.enabled"):
            arb_scan.handle_arb_scan(parse_args(["arb-scan", "--interval", "60"]), db)

    def test_without_interval_it_is_one_scan(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(arb_scan, "run_arb_scan", lambda db, **_: empty_report())
        res = arb_scan.handle_arb_scan(parse_args(["arb-scan"]), create_db(":memory:"))
        assert res is not None and res.data.events_checked == 0
