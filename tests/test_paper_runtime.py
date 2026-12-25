"""The paper runtime (`pmbot run --paper`, roadmap v0.10 §7): one cycle of
settlements, review and scan under an OS lock, with a heartbeat row, per-step
failure isolation, and no path to an order."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from pmbot.cli.parse_args import ArgError, parse_args
from pmbot.commands import run as run_mod
from pmbot.commands.run import (
    EXIT_BLOCKED,
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_PARTIAL,
    handle_run,
    lock_is_held,
    run_cycle,
    runtime_lock,
    runtime_status,
)
from pmbot.db import create_db, now_sec
from pmbot.utils import bot_config
from pmbot.utils.bot_config import reset_bot_config_cache


def ok_step(name: str, calls: list[str]) -> Any:
    def fn(db: Any) -> dict[str, int]:
        calls.append(name)
        return {"n": 1}

    return (name, fn)


def bad_step(name: str, calls: list[str]) -> Any:
    def fn(db: Any) -> dict[str, int]:
        calls.append(name)
        raise RuntimeError(f"{name} down")

    return (name, fn)


def run_args(*extra: str) -> Any:
    return parse_args(["run", "--paper", *extra])


@pytest.fixture
def db() -> Any:
    return create_db(":memory:")


@pytest.fixture
def stubbed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(
        run_mod, "STEPS", [ok_step(n, calls) for n in ("settlements", "review", "scan")]
    )
    return calls


def rows(db: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in db.execute("SELECT * FROM runs ORDER BY id")]


# 1 — a cycle writes one heartbeat row with the steps in order
def test_a_cycle_runs_every_step_in_order_and_writes_one_row(
    db: Any, stubbed: list[str]
) -> None:
    res = handle_run(run_args(), db, threading.Event())
    assert res.exit_code == EXIT_OK and stubbed == ["settlements", "review", "scan"]
    (row,) = rows(db)
    assert row["status"] == "ok" and row["finished_at"] >= row["started_at"]
    assert "settlements" in row["steps_json"] and "✓ scan" in res.human


# 2 — lock
def test_a_second_run_while_the_lock_is_held_exits_3_and_writes_nothing(
    db: Any, stubbed: list[str]
) -> None:
    with runtime_lock():
        res = handle_run(run_args(), db, threading.Event())
    assert res.exit_code == EXIT_LOCKED and rows(db) == [] and stubbed == []
    assert "already running" in res.human


def test_a_killed_holder_releases_the_lock() -> None:
    from pmbot.commands.run import lock_path

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys,time; f=open(sys.argv[1],'a+'); "
            "fcntl.flock(f.fileno(), fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)",
            lock_path(),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        assert lock_is_held()
        holder.kill()
        holder.wait(10)
        assert not lock_is_held()
    finally:
        if holder.poll() is None:
            holder.kill()


def test_the_loop_holds_the_lock_between_cycles(db: Any, stubbed: list[str]) -> None:
    stop = threading.Event()
    seen: list[bool] = []

    def on_cycle(_text: str) -> None:
        seen.append(lock_is_held())
        stop.set()  # one cycle, then stop the loop

    res = handle_run(run_args("--interval", "15"), db, stop, on_cycle=on_cycle)
    assert seen == [True] and res.exit_code == 130 and len(rows(db)) == 1
    assert not lock_is_held()


# 3 — a config problem blocks the cycle
def test_a_config_problem_blocks_the_cycle(db: Any, stubbed: list[str]) -> None:
    bot_config._config_file().write_text('{"risk.max_drawdown": 0.1', "utf-8")
    reset_bot_config_cache()
    res = handle_run(run_args(), db, threading.Event())
    assert res.exit_code == EXIT_BLOCKED and stubbed == []
    (row,) = rows(db)
    assert row["status"] == "blocked" and "cannot be read" in row["note"]


# 4 — one failed step does not stop the others
def test_a_failed_step_is_partial_and_the_others_still_run(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        run_mod,
        "STEPS",
        [
            bad_step("settlements", calls),
            ok_step("review", calls),
            bad_step("scan", calls),
        ],
    )
    res = handle_run(run_args(), db, threading.Event())
    assert res.exit_code == EXIT_PARTIAL and calls == ["settlements", "review", "scan"]
    assert [s.status for s in res.data.steps] == ["failed", "ok", "failed"]
    assert "settlements down" in res.human and rows(db)[0]["status"] == "partial"


# 5 — no path to an order
def test_a_real_cycle_never_reaches_an_order(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pmbot.polymarket.trading as pm_trading
    import pmbot.trading.orders as orders
    import pmbot.trading.reconcile as reconcile
    from pmbot.commands import scan

    def forbidden(*a: Any, **k: Any) -> Any:
        raise AssertionError("the paper runtime reached an order path")

    for mod, name in (
        (orders, "execute_order"),
        (orders, "place_limit_order"),
        (orders, "place_market_order"),
        (pm_trading, "place_limit_order"),
        (pm_trading, "place_market_order"),
        (reconcile, "sync_live"),
    ):
        monkeypatch.setattr(mod, name, forbidden)
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: [])
    r = run_cycle(db)
    assert r.status == "ok", r.steps
    assert [s.name for s in r.steps] == ["reconcile", "settlements", "review", "scan"]


def test_the_runtime_module_imports_no_order_path() -> None:
    import ast

    tree = ast.parse(Path(run_mod.__file__).read_text("utf-8"))
    forbidden = {
        "execute_order",
        "place_limit_order",
        "place_market_order",
        "sync_live",
    }
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names |= {a.name for a in node.names}
            names.add(node.module or "")
        elif isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.Call):
            f = node.func
            names.add(f.id if isinstance(f, ast.Name) else getattr(f, "attr", ""))
    assert not names & forbidden
    assert not any(n.startswith(("pmbot.trading", "..trading")) for n in names)
    assert not any("trading" in n for n in names if "." in n)


# 6 — the budget holds: a spent budget researches nothing and is still ok
def test_a_spent_budget_researches_nothing(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conftest import make_market
    from pmbot.commands import scan

    bot_config.set_bot_setting("research.daily_limit", 0)
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: [make_market()])
    monkeypatch.setattr(
        scan,
        "create_research_provider",
        lambda model=None: (_ for _ in ()).throw(AssertionError("no provider")),
    )
    r = run_cycle(db)
    assert r.status == "ok", r.steps
    assert r.steps[-1].counts["researched"] == 0


# 7 — heartbeat flags
def test_a_stale_last_ok_run_is_missed(db: Any, stubbed: list[str]) -> None:
    handle_run(run_args(), db, threading.Event())
    assert not runtime_status(db).missed
    db.execute(
        "UPDATE runs SET started_at = started_at - 3 * 3600, finished_at = finished_at - 3 * 3600"
    )
    s = runtime_status(db)  # 3 h > 2 × 60 min
    assert s.missed and "Missed" in run_mod.render_status(s)


def test_a_running_row_without_a_lock_holder_is_crashed(db: Any) -> None:
    db.execute(
        "INSERT INTO runs (started_at, status, steps_json) VALUES (?, 'running', '[]')",
        (now_sec() - 60,),
    )
    s = runtime_status(db)
    assert s.crashed == [1] and "crashed" in run_mod.render_status(s)
    assert (
        db.execute("SELECT status FROM runs").fetchone()[0] == "running"
    )  # not rewritten
    with runtime_lock():
        assert runtime_status(db).crashed == []  # held: it is running


def test_status_never_run_and_portfolio_line(db: Any, stubbed: list[str]) -> None:
    res = handle_run(parse_args(["run", "--status"]), db, threading.Event())
    assert "Never run" in res.human and rows(db) == []
    assert run_mod.status_line(db) is None
    handle_run(run_args(), db, threading.Event())
    line = run_mod.status_line(db)
    assert line is not None and "last ok" in line


# 8 — a stop signal: the step in progress finishes, the rest are skipped
def test_a_stop_during_a_step_is_interrupted_and_keeps_earlier_results(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = threading.Event()
    calls: list[str] = []

    def review(db: Any) -> dict[str, int]:
        calls.append("review")
        stop.set()  # SIGTERM arrives during this step
        return {"n": 2}

    monkeypatch.setattr(
        run_mod,
        "STEPS",
        [ok_step("settlements", calls), ("review", review), ok_step("scan", calls)],
    )
    res = handle_run(run_args(), db, stop, stop_code=lambda: 143)
    assert res.exit_code == 143 and calls == ["settlements", "review"]
    assert [s.status for s in res.data.steps] == ["ok", "ok", "skipped"]
    assert rows(db)[0]["status"] == "interrupted"


def test_sigterm_stops_a_real_process_after_the_step(tmp_path: Path) -> None:
    """End to end: a SIGTERM while a cycle runs gives exit 143 and an
    interrupted row."""
    home = tmp_path / "home"
    home.mkdir()
    script = tmp_path / "slow.py"
    script.write_text(
        "import sys, time\n"
        "from pmbot.commands import run\n"
        "def slow(db):\n"
        "    print('in step', flush=True); time.sleep(3); return {}\n"
        "run.STEPS = [('settlements', slow), ('scan', slow)]\n"
        "from pmbot.cli.main import main\n"
        "sys.exit(main(['run', '--paper']))\n"
    )
    env = {**os.environ, "PM_BOT_HOME": str(home)}
    p = subprocess.Popen(
        [sys.executable, str(script)], env=env, stdout=subprocess.PIPE, text=True
    )
    assert p.stdout is not None and p.stdout.readline().strip() == "in step"
    p.terminate()
    assert p.wait(30) == 143
    db = create_db(str(home / "polymarket-bot.db"))
    assert db.execute("SELECT status FROM runs").fetchone()[0] == "interrupted"


# 9 — refusals
def test_run_needs_paper_and_a_15_minute_interval(db: Any) -> None:
    with pytest.raises(ArgError, match="--paper"):
        handle_run(parse_args(["run"]), db, threading.Event())
    with pytest.raises(ArgError, match="at least 15"):
        handle_run(run_args("--interval", "5"), db, threading.Event())


def test_parser() -> None:
    a = parse_args(["run", "--paper", "--interval", "60"])
    assert a.command == "run" and a.paper is True and a.interval == 60
    assert parse_args(["run", "--status"]).status


def test_runtime_settings_have_ranges() -> None:
    from pmbot.utils.bot_config import coerce_setting

    assert coerce_setting("runtime.closing_within_days", "0") == 0
    for key, raw in (
        ("runtime.scan_limit", "0"),
        ("runtime.expected_interval_min", "5"),
        ("runtime.closing_within_days", "-1"),
    ):
        with pytest.raises(ValueError, match=key):
            coerce_setting(key, raw)


def test_a_cycle_is_quick_when_nothing_is_due(db: Any, stubbed: list[str]) -> None:
    t = time.monotonic()
    run_cycle(db)
    assert time.monotonic() - t < 5
