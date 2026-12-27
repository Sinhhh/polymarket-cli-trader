"""Unattended operation (roadmap v0.12 §4): alerts, the clock check, daily
backups and the count of stuck exits. HTTP goes to a real local server."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import move_home
from pmbot.autonomy import steps
from pmbot.cli.parse_args import parse_args
from pmbot.commands import run as run_mod
from pmbot.commands.notify import handle_notify
from pmbot.commands.run import handle_run
from pmbot.db import create_db, now_sec
from pmbot.ops import backup, clock, notify
from pmbot.utils.bot_config import guarded_settings, set_bot_setting

TOKEN = "123456:MARKER-telegram-token"
CHAT = "MARKER-chat-42"
BEAT = "/ping/MARKER-heartbeat-id"


class Server:
    """What was asked of the two services, and how they answer."""

    def __init__(self) -> None:
        self.beats = 0
        self.texts: list[str] = []
        self.status = 200
        self.delay = 0.0
        self.bodies: list[bytes] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _do(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                time.sleep(outer.delay)
                if self.path == BEAT:
                    outer.beats += 1
                    outer.bodies.append(body)
                elif self.path == f"/bot{TOKEN}/sendMessage":
                    d = json.loads(body)
                    assert d["chat_id"] == CHAT
                    if outer.status == 200:
                        outer.texts.append(d["text"])
                try:
                    self.send_response(outer.status)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                except OSError:
                    pass  # the client gave up waiting

            do_GET = do_POST = _do

            def log_message(self, *a: Any) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(
            target=self.http.serve_forever, args=(0.02,), daemon=True
        ).start()


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    s = Server()
    monkeypatch.setenv("PM_BOT_HEARTBEAT_URL", s.url + BEAT)
    monkeypatch.setenv("PM_BOT_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setenv("PM_BOT_TELEGRAM_CHAT", CHAT)
    monkeypatch.setattr(notify, "TELEGRAM_API", s.url)
    yield s
    s.http.shutdown()


@pytest.fixture
def db() -> Any:
    return create_db(":memory:")


def step(name: str = "scan", error: str | None = None) -> Any:
    def fn(db: Any) -> dict[str, int]:
        if error:
            raise RuntimeError(error)
        return {"n": 1}

    return (name, fn)


def cycle(db: Any, monkeypatch: pytest.MonkeyPatch, *steps_: Any) -> Any:
    monkeypatch.setattr(run_mod, "STEPS", list(steps_) or [step()])
    return handle_run(parse_args(["run", "--paper"]), db, threading.Event())


# --- alerts ------------------------------------------------------------------------


def test_nothing_is_sent_or_stored_without_a_channel(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notify, "_send", lambda *a, **k: pytest.fail("sent"))
    assert cycle(db, monkeypatch, step(error="x")).exit_code == 1
    assert not db.execute("SELECT 1 FROM meta WHERE key = 'alert_state'").fetchone()


def test_an_ok_cycle_beats_with_no_data_and_says_nothing(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    cycle(db, monkeypatch)
    assert server.beats == 1 and server.bodies == [b""] and server.texts == []


def test_a_lasting_problem_is_one_message_and_its_end_another(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(5):
        cycle(db, monkeypatch, step(error="down"))
    assert server.beats == 5  # it runs: silence means it does not
    assert len(server.texts) == 1 and "scan failed" in server.texts[0]
    cycle(db, monkeypatch)
    cycle(db, monkeypatch)
    assert len(server.texts) == 2 and "Over" in server.texts[1]


def test_a_blocked_cycle_looks_like_silence_but_is_told(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_mod, "_preflight", lambda db: "config: bad")
    assert cycle(db, monkeypatch).exit_code == 2
    assert server.beats == 0 and "blocked" in server.texts[0]


def test_an_interrupted_cycle_sends_nothing(db: Any, server: Server) -> None:
    stop = threading.Event()
    stop.set()
    handle_run(parse_args(["run", "--paper"]), db, stop)
    assert server.beats == 0 and server.texts == []


@pytest.mark.parametrize("fault", ["500", "slow", "refused"])
def test_a_failing_service_changes_nothing_about_the_cycle(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr(notify, "TIMEOUT", 0.3)
    if fault == "500":
        server.status = 500
    elif fault == "slow":
        server.delay = 2.0
    else:
        monkeypatch.setenv("PM_BOT_HEARTBEAT_URL", "http://127.0.0.1:9" + BEAT)
        monkeypatch.setattr(notify, "TELEGRAM_API", "http://127.0.0.1:9")
    t = time.monotonic()
    res = cycle(db, monkeypatch, step(error="down"))
    assert time.monotonic() - t < 1.5
    row = db.execute("SELECT status, note FROM runs").fetchone()
    assert res.exit_code == 1 and tuple(row) == ("partial", None)
    assert "MARKER" not in res.human and "alert" in res.human
    if fault == "500":  # not delivered: told again at the next cycle
        server.status = 200
        cycle(db, monkeypatch, step(error="down"))
        assert len(server.texts) == 1


def test_an_error_inside_the_alerts_never_reaches_the_cycle(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any) -> Any:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(notify, "conditions", boom)
    assert cycle(db, monkeypatch).exit_code == 0
    assert server.beats == 1  # the cycle itself ran


def test_no_secret_leaves_in_a_message_or_the_output(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, pk = "sk-MARKER-anthropic-key", "0x" + "ab" * 32
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", pk)
    monkeypatch.setattr(
        steps,
        "degraded_reason",
        lambda db, ctx: f"research blocked: {key} {pk} {TOKEN}",
    )
    set_bot_setting("autonomy.paper", True)
    cycle(db, monkeypatch)
    (text,) = server.texts
    assert "research blocked" in text and "MARKER" not in text and pk not in text


def test_amounts_are_hidden() -> None:
    text = notify.redact("realized $-5.25 ≠ $1,234.50, $7 from 3 fills")
    assert text == "realized $*** ≠ $***, $*** from 3 fills"


def test_kill_switch_anomaly_and_breaker_are_told_without_money(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pmbot.autonomy.reconcile import Anomaly
    from pmbot.risk.circuit_breaker import CircuitBreakerStatus

    set_bot_setting("autonomy.paper", True)
    monkeypatch.setattr(notify, "kill_switch_on", lambda: True)
    monkeypatch.setattr(
        notify,
        "check_circuit_breaker",
        lambda db, mode: CircuitBreakerStatus(
            True, "Drawdown 23.4% >= max 20%", "paper"
        ),
    )
    found = [Anomaly("order_stuck", "order #7 has no fill", order_ref=7)]
    monkeypatch.setattr(notify, "find_anomalies", lambda db: found)
    cycle(db, monkeypatch)
    text = server.texts[0]
    assert "Kill switch" in text and "Circuit breaker" in text and "order #7" in text
    assert "23.4" not in text  # P3 forbids looking at results
    found.append(Anomaly("order_stuck", "order #8 has no fill", order_ref=8))
    cycle(db, monkeypatch)
    assert len(server.texts) == 2
    assert "order #8" in server.texts[1] and "order #7" not in server.texts[1]


def test_a_position_without_a_view_is_told_after_six_hours(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_bot_setting("autonomy.paper", True)
    since = now_sec() - 5 * 3600
    monkeypatch.setattr(
        notify, "unreviewed", lambda db: [steps.Unreviewed(3, "will-x", since, "limit")]
    )
    cycle(db, monkeypatch)
    assert server.texts == []
    since -= 2 * 3600
    cycle(db, monkeypatch)
    assert "will-x" in server.texts[0]


def test_a_cycle_killed_halfway_is_told_by_the_next(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.execute("INSERT INTO runs (started_at, status) VALUES (1, 'running')")
    cycle(db, monkeypatch)
    assert "#1" in server.texts[0] and "crashed" in server.texts[0]


def counted(name: str, warning: str | None = None, **counts: int) -> Any:
    return (name, lambda db: counts | ({"warning": warning} if warning else {}))


def scan_step(ok: int, failed: int = 0, not_started: int = 0) -> Any:
    return counted(
        "scan", researched=ok, research_failed=failed, not_started=not_started
    )


BAD = scan_step(5, failed=5)  # half: not degraded


def test_research_that_keeps_failing_is_told_at_the_third_cycle(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_bot_setting("autonomy.paper", True)
    for _ in range(2):
        cycle(db, monkeypatch, BAD)
    assert server.texts == []  # one bad hour or two is in the daily summary
    for _ in range(4):
        cycle(db, monkeypatch, BAD)
    (text,) = server.texts
    assert "5 failed" in text and "of 10" in text
    cycle(db, monkeypatch, scan_step(10))
    assert len(server.texts) == 2 and "Over" in server.texts[1]


def test_failures_that_come_and_go_are_not_told(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(4):
        cycle(db, monkeypatch, BAD)
        cycle(db, monkeypatch, BAD)
        cycle(db, monkeypatch, scan_step(10))
    assert server.texts == []


def test_a_cycle_with_nothing_to_research_decides_nothing(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The day's budget is used up, or every report is fresh."""
    nothing = scan_step(0)
    for s in (BAD, nothing, BAD, nothing, nothing):
        cycle(db, monkeypatch, s)
    assert server.texts == []
    cycle(db, monkeypatch, BAD)
    assert len(server.texts) == 1
    cycle(db, monkeypatch, nothing)
    assert len(server.texts) == 1  # not over


@pytest.mark.parametrize("failed", [1, 0])
def test_a_busy_provider_that_starts_nothing_is_told(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch, failed: int
) -> None:
    set_bot_setting("autonomy.paper", True)
    for _ in range(3):
        cycle(
            db,
            monkeypatch,
            counted("held_refresh", refreshed=0, failed=failed, not_started=2),
            scan_step(0, not_started=16),
        )
    (text,) = server.texts
    assert "18 not started" in text and f"{failed} failed" in text
    assert f"of {18 + failed}" in text


@pytest.mark.parametrize("autonomy", [True, False])
def test_blocked_research_is_told_at_once(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch, autonomy: bool
) -> None:
    set_bot_setting("autonomy.paper", autonomy)

    def blocked(db: Any) -> dict[str, int]:
        steps.current().research_blocked = "credit limit reached"
        return {"research_blocked": 1}

    for _ in range(4):
        cycle(db, monkeypatch, ("scan", blocked))
    (text,) = server.texts
    assert text.count("credit limit reached") == 1


def test_a_clock_that_stays_unread_is_told(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_bot_setting("autonomy.paper", True)

    def down() -> float:
        raise OSError("no route")

    monkeypatch.setattr(clock, "exchange_time", down)
    step_ = ("reconcile", run_mod.step_reconcile)
    for _ in range(2):
        cycle(db, monkeypatch, step_)
    assert server.texts == []
    cycle(db, monkeypatch, step_)
    assert "clock" in server.texts[0]
    monkeypatch.setattr(clock, "exchange_time", time.time)
    cycle(db, monkeypatch, step_)
    assert len(server.texts) == 2 and "Over" in server.texts[1]


def test_the_summary_says_what_research_used(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pmbot.research.roles import record_usage
    from pmbot.research.types import Usage

    used = Usage(llm_calls=1, web_searches=2, input_tokens=9_000, output_tokens=1_500)
    for _ in range(2):
        record_usage(db, "m", "single", used, 1, "measured")
    record_usage(db, "m", "single", Usage(2, 2), None, "worst_case", "boom")
    record_usage(db, "m", "single", Usage(), None, "rejected", "no credit")
    cycle(db, monkeypatch)
    now = time.time()
    monkeypatch.setattr(notify.time, "time", lambda: now + 86_400)
    cycle(db, monkeypatch)
    (text,) = server.texts
    assert "4 LLM calls" in text and "6 searches" in text
    assert "18,000 in" in text and "3,000 out" in text
    assert "1 run without a full count" in text


def test_one_summary_a_day_counts_only(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    cycle(db, monkeypatch)
    now = time.time()
    monkeypatch.setattr(notify.time, "time", lambda: now + 86_400)
    cycle(db, monkeypatch)
    cycle(db, monkeypatch)
    (text,) = server.texts
    assert "1 ok" in text and "$" not in text and "P&L" not in text


def test_alerts_can_be_muted(
    db: Any, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_bot_setting("runtime.alerts", False)
    cycle(db, monkeypatch, step(error="down"))
    assert server.beats == 1 and server.texts == []


# --- pmbot notify --------------------------------------------------------------------


def test_notify_lists_the_channels_without_their_values(server: Server) -> None:
    res = handle_notify(parse_args(["notify"]))
    assert res.exit_code == 0 and server.beats == 0 and server.texts == []
    assert "MARKER" not in res.human + json.dumps(res.data)


def test_notify_test_sends_one_of_each(server: Server) -> None:
    res = handle_notify(parse_args(["notify", "--test"]))
    assert res.exit_code == 0 and server.beats == 1 and len(server.texts) == 1


def test_notify_test_fails_when_a_channel_fails_or_none_is_set(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.status = 404
    res = handle_notify(parse_args(["notify", "--test"]))
    assert res.exit_code == 1 and "404" in res.human and "MARKER" not in res.human
    for n in ("HEARTBEAT_URL", "TELEGRAM_TOKEN", "TELEGRAM_CHAT"):
        monkeypatch.delenv(f"PM_BOT_{n}")
    assert handle_notify(parse_args(["notify", "--test"])).exit_code == 1


def test_an_error_that_quotes_the_address_is_not_shown(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PM_BOT_HEARTBEAT_URL", "http://localhost:MARKER/x")
    assert "MARKER" not in handle_notify(parse_args(["notify", "--test"])).human
    res = cycle(db, monkeypatch)
    assert "heartbeat not delivered" in res.human and "MARKER" not in res.human


def test_a_half_configured_telegram_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PM_BOT_TELEGRAM_TOKEN", TOKEN)
    res = handle_notify(parse_args(["notify", "--test"]))
    assert res.exit_code == 1 and "PM_BOT_TELEGRAM_CHAT" in res.human


# --- clock ---------------------------------------------------------------------------


@pytest.mark.parametrize(("off", "blocked"), [(31, True), (-31, True), (29, False)])
def test_a_wrong_clock_stops_entries_only(
    db: Any, monkeypatch: pytest.MonkeyPatch, off: int, blocked: bool
) -> None:
    set_bot_setting("autonomy.paper", True)
    monkeypatch.setattr(clock, "exchange_time", lambda: time.time() + off)
    ctx = steps.begin_cycle(1)
    out = steps.step_reconcile(db)
    assert ("warning" in out) == blocked
    assert ("clock" in (steps.degraded_reason(db, ctx) or "")) == blocked
    ctx.review_rows = []
    assert steps.step_exits(db)["exits"] == 0  # runs


def test_an_unreadable_exchange_clock_is_only_a_warning(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down() -> float:
        raise ConnectionError("no route")

    set_bot_setting("autonomy.paper", True)
    monkeypatch.setattr(clock, "exchange_time", down)
    ctx = steps.begin_cycle(1)
    assert "clock" in str(steps.step_reconcile(db)["warning"])
    assert steps.degraded_reason(db, ctx) is None


def test_the_clock_is_not_read_with_autonomy_off(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clock, "exchange_time", lambda: pytest.fail("read"))
    steps.begin_cycle(1)
    steps.step_reconcile(db)


def test_skew_allows_for_the_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow answer is not a wrong clock: the exchange read it halfway."""
    now = [1000.0]
    monkeypatch.setattr(clock.time, "time", lambda: now[0])

    def slow() -> float:
        now[0] += 4
        return 1002.0

    monkeypatch.setattr(clock, "exchange_time", slow)
    assert clock.skew() == 0


# --- backup --------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


def names(home: Path) -> list[str]:
    return sorted(p.name for p in (home / "backups").glob("*"))


def test_one_checked_backup_a_day(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = create_db(str(home / "polymarket-bot.db"))
    cycle(db, monkeypatch)
    (one,) = names(home)
    cycle(db, monkeypatch)
    assert names(home) == [one]
    path = home / "backups" / one
    assert path.stat().st_mode & 0o777 == 0o600
    b = sqlite3.connect(path)
    assert b.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


def test_only_its_own_old_files_are_deleted(home: Path) -> None:
    db = create_db(str(home / "polymarket-bot.db"))
    set_bot_setting("runtime.backup_keep", 2)
    folder = home / "backups"
    folder.mkdir()
    keep = ["polymarket-bot-v12-20250101T000000Z-abcdef.db", "mine.db", "daily-x.db"]
    old = [f"polymarket-bot-daily-202501{d:02d}.db" for d in (1, 2, 3)]
    for n in keep + old + ["polymarket-bot-daily-20250103.db.partial"]:
        (folder / n).write_text("x")
    new = backup.daily_backup(db)
    assert new is not None
    assert names(home) == sorted([*keep, old[-1], new.name])


def test_zero_makes_and_deletes_nothing(home: Path) -> None:
    db = create_db(str(home / "polymarket-bot.db"))
    set_bot_setting("runtime.backup_keep", 0)
    (home / "backups").mkdir()
    (home / "backups" / "polymarket-bot-daily-20250101.db").write_text("x")
    assert backup.daily_backup(db) is None and len(names(home)) == 1


def test_a_failed_backup_is_told_and_costs_no_older_one(
    home: Path, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = create_db(str(home / "polymarket-bot.db"))
    set_bot_setting("runtime.backup_keep", 1)
    (home / "backups").mkdir()
    (home / "backups" / "polymarket-bot-daily-20250101.db").write_text("x")

    def full(*a: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup, "copy_database", full)
    res = cycle(db, monkeypatch)
    assert res.exit_code == 0 and "backup" in res.human
    assert names(home) == ["polymarket-bot-daily-20250101.db"]
    assert "backup" in server.texts[0].lower() and server.beats == 1


def test_kill_9_during_a_backup(home: Path) -> None:
    path = home / "polymarket-bot.db"
    create_db(str(path)).close()
    (home / "backups").mkdir()
    old = home / "backups" / "polymarket-bot-daily-20250101.db"
    old.write_text("x")
    code = f"""
import os, signal
from pmbot.db import create_db
from pmbot.ops import backup
real = backup.copy_database
def die(*a):
    real(*a)
    os.kill(os.getpid(), signal.SIGKILL)
backup.copy_database = die
backup.daily_backup(create_db({str(path)!r}))
"""
    env = {**os.environ, "PM_BOT_HOME": str(home), "PYTHONPATH": "src"}
    p = subprocess.run([sys.executable, "-c", code], env=env)
    assert p.returncode == -signal.SIGKILL
    assert old.exists() and any(n.endswith(".partial") for n in names(home))
    db = create_db(str(path))
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert backup.daily_backup(db) is not None
    assert not any(n.endswith(".partial") for n in names(home))


# --- stuck exits ---------------------------------------------------------------------


def test_stuck_exits_are_counted_per_epoch(db: Any) -> None:
    from pmbot.autonomy.status import stuck_exits

    def skip(run: int, pos: int, at: int, reason: str, epoch: int = 1) -> None:
        steps.insert_decision(
            db,
            run_id=run,
            created_at=at,
            kind="exit",
            market_id=str(pos),
            position_id=pos,
            review_key=run,
            status="skipped",
            reason=reason,
            epoch_id=epoch,
        )

    db.execute("PRAGMA foreign_keys = OFF")
    h = 3600
    for run, at in ((1, 0), (2, h), (3, 2 * h), (5, 9 * h)):
        skip(run, 7, at, "unreviewed (REFRESH): daily limit")
    skip(4, 7, 3 * h, "WATCH")
    skip(1, 8, 0, "hold to resolution: event started")
    skip(6, 9, 10 * h, "unreviewed (RESEARCH): busy", epoch=2)
    s = stuck_exits(db, 1)
    assert (s.positions, s.cycles, s.longest_seconds) == (1, 4, 2 * h)
    assert stuck_exits(db, 2).cycles == 1 and stuck_exits(db, 3).cycles == 0


# --- what must not change ------------------------------------------------------------


def test_the_new_settings_start_no_new_epoch() -> None:
    assert not {"runtime.alerts", "runtime.backup_keep"} & set(guarded_settings())
