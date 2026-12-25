"""runtime.active_hours and the data-progress lines of `pmbot run --status`
(0.10.3): a missed run is only counted inside the scheduled local hours, and
the status shows how far the data is from a read, as counts only."""

from __future__ import annotations

import calendar
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from pmbot.cli.parse_args import parse_args
from pmbot.commands import run as run_mod
from pmbot.commands.run import active_seconds, data_progress, runtime_status
from pmbot.db import create_db
from pmbot.utils.bot_config import (
    coerce_setting,
    config_problem,
    parse_active_hours,
    set_bot_setting,
)
from test_research_ab import always, pair  # noqa: F401 — fixture

H = 3600


def utc(*args: int) -> int:
    return calendar.timegm((*args, 0, 0, 0, 0)[:9])  # type: ignore[arg-type]


@pytest.fixture
def budapest(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "Europe/Budapest")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def ok_run(db: Any, finished: int) -> None:
    db.execute(
        "INSERT INTO runs (started_at, finished_at, status, steps_json) VALUES (?, ?, 'ok', '[]')",
        (finished - 60, finished),
    )


# --- the setting -----------------------------------------------------------


def test_parse_active_hours() -> None:
    assert parse_active_hours("") is None and parse_active_hours("  ") is None
    assert parse_active_hours("8-17") == (8, 17)
    assert parse_active_hours(" 22 - 6 ") == (22, 6)
    for bad in ("8", "8-24", "a-b", "8-17-20", "-1-5"):
        with pytest.raises(ValueError):
            parse_active_hours(bad)


def test_config_refuses_a_bad_window_and_reports_a_stored_one() -> None:
    assert coerce_setting("runtime.active_hours", "8-17") == "8-17"
    with pytest.raises(ValueError, match="runtime.active_hours"):
        coerce_setting("runtime.active_hours", "8 to 17")
    set_bot_setting("runtime.active_hours", "25-3")  # written around the check
    assert "runtime.active_hours" in (config_problem() or "")


# --- active seconds ----------------------------------------------------------


def test_every_hour_counts_without_a_window() -> None:
    assert active_seconds(0, 5 * H, None) == 5 * H
    assert active_seconds(10, 5, (8, 17)) == 0


def test_only_the_window_counts(budapest: None) -> None:
    # 2026-12-27 17:10 CET (16:10 UTC) to 2026-12-28 08:30 CET (07:30 UTC)
    t0, t1 = utc(2026, 12, 27, 16, 10), utc(2026, 12, 28, 7, 30)
    assert active_seconds(t0, t1, (8, 17)) == 50 * 60 + 30 * 60


def test_a_window_may_wrap_midnight(budapest: None) -> None:
    day = utc(2026, 12, 27, 23)  # 2026-12-28 00:00 CET
    assert active_seconds(day, day + 24 * H, (22, 5)) == 8 * H  # 22,23,0..5


def test_dst_days_count_local_hours(budapest: None) -> None:
    # 2027-03-28: clocks go 02:00 -> 03:00 in Budapest; 08:00-17:59 is still 10 h
    start = utc(2027, 3, 27, 23)  # 00:00 CET
    end = utc(2027, 3, 28, 22)  # next 00:00 CEST (a 23-hour day)
    assert active_seconds(start, end, (8, 17)) == 10 * H


# --- missed --------------------------------------------------------------------


def test_the_night_is_not_a_miss_inside_the_window(
    budapest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = create_db(":memory:")
    ok_run(db, utc(2026, 12, 27, 16, 10))  # 17:10 CET, the day's last run
    monkeypatch.setattr(run_mod, "now_sec", lambda: utc(2026, 12, 28, 7, 30))
    assert runtime_status(db).missed  # every hour counts: 15 h without an ok
    set_bot_setting("runtime.active_hours", "8-17")
    s = runtime_status(db)
    assert not s.missed and s.in_active_hours  # 08:30: 80 active minutes
    text = run_mod.render_status(s)
    assert "active hours 08:00-17:59 local" in text and "Missed" not in text
    monkeypatch.setattr(run_mod, "now_sec", lambda: utc(2026, 12, 28, 9, 30))
    s = runtime_status(db)  # 10:30 CET: 200 active minutes > 2 × 60
    assert s.missed and "(active hours only)" in run_mod.render_status(s)


def test_outside_the_window_says_no_run_is_expected(
    budapest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = create_db(":memory:")
    ok_run(db, utc(2026, 12, 27, 16, 10))
    set_bot_setting("runtime.active_hours", "8-17")
    monkeypatch.setattr(run_mod, "now_sec", lambda: utc(2026, 12, 27, 21))  # 22:00
    s = runtime_status(db)
    assert not s.missed and not s.in_active_hours
    assert "outside them, no run expected" in run_mod.render_status(s)


# --- progress ------------------------------------------------------------------


def test_progress_counts_without_a_score(always: None) -> None:  # noqa: F811
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.7, True)
    pair(db, "2", 0.4, 0.3, None)
    p = data_progress(db)
    assert (p.resolved_markets, p.unresolved_markets, p.min_sample) == (1, 1, 30)
    assert (p.ab_pairs, p.ab_scored, p.next_read_at) == (2, 1, None)
    lines = "\n".join(run_mod._progress_lines(p))
    assert "1/30 resolved events (1 markets) (need 29 more" in lines
    assert "2 pairs, 1 scored" in lines and "--record" in lines
    assert "brier" not in lines.lower() and "0.6" not in lines  # no score shown


def test_status_shows_progress_once_the_runtime_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = create_db(":memory:")
    res = run_mod.handle_run(parse_args(["run", "--status"]), db, threading.Event())
    assert "Data (" not in res.human  # never run: nothing to show
    ok_run(db, int(time.time()))
    text = run_mod.render_status(runtime_status(db))
    assert "Data (single)  0/30 resolved events" in text
    assert "A/B" not in text  # no pair yet
