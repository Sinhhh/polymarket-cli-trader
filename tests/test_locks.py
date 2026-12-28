"""The kill switch, guarded settings and BUYs in one order, across processes
(roadmap v0.11.1 §4). The child process places BUYs; this one kills and writes."""

from __future__ import annotations

import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from pmbot.db import create_db
from pmbot.db.repo import get_open_positions
from pmbot.risk import mandate
from pmbot.risk.mandate import (
    engage_kill_switch,
    kill_switch_on,
    release_kill_switch,
)
from pmbot.utils import bot_config
from pmbot.utils.bot_config import (
    DEFAULT_SETTINGS,
    UNGUARDED,
    get_bot_setting,
    guarded_settings,
    is_guarded,
    pinned_settings,
    reset_bot_config_cache,
    set_bot_setting,
)
from pmbot.utils.locks import LockTimeoutError, config_lock, order_lock

CHILD = r"""
import json, os, sys, time
from pathlib import Path
home, tests, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
sys.path.insert(0, tests)
from types import SimpleNamespace as NS
from conftest import fresh_live_snapshot
os.environ["PM_BOT_HOME"] = str(home)  # conftest points it at a folder of its own
from pmbot.db import create_db
from pmbot.polymarket.public import set_public_client_for_tests
from pmbot.trading import orders
from pmbot.trading.bankroll import Bankroll, get_bankroll
import pmbot.risk.exposure as exposure, pmbot.trading.reconcile as rec
from test_paper_depth import req

book = NS(asset_id="yes-asset", timestamp=None,
          bids=[NS(price="0.48", size="1000000")], asks=[NS(price="0.52", size="1000000")])
set_public_client_for_tests(NS(get_order_book=lambda **_: book))
db = create_db(str(home / "bot.db"))
paper = mode != "live"

def wait(name):
    (home / f"at-{name}").touch()
    while not (home / f"go-{name}").exists():
        time.sleep(0.002)

def hold():  # between B3 and the end of B4, if the test asks for it
    if (home / "hold").exists():
        wait("locked")

if paper:
    real = orders.paper_buy_limits_problem
    def limits(d, p):
        out = real(d, p)
        hold()
        return out
    orders.paper_buy_limits_problem = limits
    # The time a commit ended, read before the lock is released: read after it,
    # a busy machine can put a confirmed kill in between.
    ended, commit = [0.0], orders._commit_paper
    def timed(*a, **k):
        out = commit(*a, **k)
        ended[0] = time.monotonic()
        return out
    orders._commit_paper = timed
else:
    def refresh(d, paper):
        fresh_live_snapshot(d)
        return Bankroll(1000.0, "live")
    exposure.live_sources = lambda: ([], [])
    orders.refresh_risk_snapshot = refresh
    rec.live_buy_block_reason = lambda d, asset: None
    from pmbot.polymarket import access
    from pmbot.polymarket import allowance
    access.trading_problem = lambda: None
    allowance.buy_problem = lambda *a: None
    def post(**kw):
        hold()
        with open(home / "sent", "a") as f:
            f.write("x")
        return NS(error=None, order_id="ox", status="matched", making_amount="10.4", taking_amount="20")
    orders.place_market_order = post

def buy(before_commit=None):
    p = orders.prepare_order(db, req(shares=20, paper=paper))
    if before_commit:
        before_commit()
    orders.commit_prepared(db, p)
    return p

if mode == "loop":
    log = open(home / "buys", "a", buffering=1)
    while not (home / "stop").exists():
        try:
            p = buy()
        except orders.OrderRejectedError as e:
            (home / "last-refusal").write_text(str(e))
            time.sleep(0.0005)
            continue
        log.write(json.dumps([ended[0], p.guarded["mandate.max_notional_per_order"]]) + "\n")
else:
    for n in (1, 2):
        try:
            buy((lambda: wait("prepared")) if n == 1 and (home / "pause").exists() else None)
            out = "bought"
        except orders.OrderRejectedError as e:
            out = f"refused {e}"
        (home / f"tmp{n}").write_text(json.dumps([time.monotonic(), out]))
        os.replace(home / f"tmp{n}", home / f"result{n}")
        wait(f"next{n}")
"""


class Child:
    def __init__(self, home: Path, mode: str) -> None:
        self.home = home
        script = home / "child.py"
        script.write_text(CHILD)
        self.p = subprocess.Popen(
            [sys.executable, str(script), str(home), str(Path(__file__).parent), mode],
            stderr=subprocess.PIPE,
        )

    def _until(self, path: Path) -> None:
        end = time.monotonic() + 30
        while not path.exists():
            if self.p.poll() is not None:
                raise AssertionError(self.p.stderr.read().decode()[-2000:])  # type: ignore[union-attr]
            assert time.monotonic() < end, f"no {path.name}"
            time.sleep(0.002)

    def at(self, name: str) -> None:
        self._until(self.home / f"at-{name}")

    def go(self, name: str) -> None:
        (self.home / f"go-{name}").touch()

    def result(self, n: int = 1) -> tuple[float, str]:
        self._until(self.home / f"result{n}")
        at, out = json.loads((self.home / f"result{n}").read_text())
        return at, out

    @property
    def sent(self) -> int:
        f = self.home / "sent"
        return len(f.read_text()) if f.exists() else 0


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PM_BOT_HOME", str(tmp_path))
    reset_bot_config_cache()
    for k, v in {
        "paper.bankroll": 1e9,
        "mandate.max_total_exposure": 1e9,
        "mandate.max_daily_loss": 1e9,
        "risk.daily_loss_limit": 1e9,
    }.items():
        set_bot_setting(k, v)
    create_db(str(tmp_path / "bot.db")).close()
    return tmp_path


@pytest.fixture
def spawn(home: Path) -> Iterator[Any]:
    children: list[Child] = []

    def start(mode: str, *flags: str) -> Child:
        for f in flags:
            (home / f).touch()
        children.append(Child(home, mode))
        return children[-1]

    yield start
    for c in children:
        c.p.kill()
        c.p.wait()
        c.p.stderr.close()  # type: ignore[union-attr]


class Background:
    """Run fn in a thread and keep its result and the time it returned."""

    def __init__(self, fn: Any) -> None:
        self.out: Any = None
        self.at = 0.0

        def run() -> None:
            try:
                self.out = fn()
            except Exception as e:  # noqa: BLE001
                self.out = e
            self.at = time.monotonic()

        self.t = threading.Thread(target=run)
        self.t.start()

    def running(self) -> bool:
        self.t.join(0.15)
        return self.t.is_alive()

    def result(self) -> Any:
        self.t.join(20)
        assert not self.t.is_alive(), "deadlock"
        return self.out


modes = pytest.mark.parametrize("mode", ["paper", "live"])


@modes
class TestKillAgainstABuy:
    def test_a_kill_before_the_check_refuses_it(
        self, home: Path, spawn: Any, mode: str
    ) -> None:
        c = spawn(mode, "pause")
        c.at("prepared")
        assert engage_kill_switch() is True
        c.go("prepared")
        assert "Kill switch" in c.result()[1]
        assert c.sent == 0 and get_open_positions(create_db(str(home / "bot.db"))) == []

    def test_b_kill_after_the_check_waits_for_the_buy(
        self, home: Path, spawn: Any, mode: str
    ) -> None:
        c = spawn(mode, "hold")
        c.at("locked")
        k = Background(engage_kill_switch)
        assert k.running() and kill_switch_on()
        c.go("locked")
        ended, out = c.result()
        assert out == "bought" and k.result() is True and k.at >= ended - 0.05
        c.go("next1")
        assert "Kill switch" in c.result(2)[1]

    def test_c_a_buy_longer_than_the_wait_is_not_confirmed(
        self, home: Path, spawn: Any, mode: str
    ) -> None:
        c = spawn(mode, "hold")
        c.at("locked")
        assert engage_kill_switch(wait=0.1) is False
        assert kill_switch_on()
        c.go("locked")
        assert c.result()[1] == "bought"
        c.go("next1")
        assert "Kill switch" in c.result(2)[1]
        assert engage_kill_switch() is True

    def test_d_a_buy_killed_while_holding_the_lock_releases_it(
        self, spawn: Any, mode: str
    ) -> None:
        c = spawn(mode, "hold")
        c.at("locked")
        c.p.send_signal(signal.SIGKILL)
        c.p.wait()
        assert engage_kill_switch(wait=2) is True
        with order_lock(1), config_lock(1):
            pass


def test_e_a_resume_before_the_lock_does_not_win(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, once = mandate.order_lock, [True]

    def lock(wait: float) -> Any:
        if once.pop() if once else False:
            release_kill_switch()  # between K1 and K2
            assert not kill_switch_on()
        return real(wait)

    monkeypatch.setattr(mandate, "order_lock", lock)
    assert engage_kill_switch() is True
    assert kill_switch_on()


def test_f_a_sell_never_waits_for_the_lock(home: Path, stub_book: Any) -> None:
    from pmbot.trading.orders import execute_order
    from test_paper_depth import req

    stub_book([("0.48", "1000")], [("0.52", "1000")])
    db = create_db(":memory:")
    execute_order(db, req(shares=20))
    with order_lock(1):
        t = time.monotonic()
        assert execute_order(db, req(shares=20, action="sell")).shares == 20
        assert time.monotonic() - t < 1


def test_a_buy_that_cannot_get_the_lock_is_refused(
    home: Path, stub_book: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pmbot.trading import orders
    from test_paper_depth import req

    stub_book([("0.48", "1000")], [("0.52", "1000")])
    monkeypatch.setattr(orders, "BUY_LOCK_WAIT", 0.05)
    db = create_db(":memory:")
    with order_lock(1), pytest.raises(orders.CommitRefusedError) as e:
        orders.execute_order(db, req(shares=20))
    assert e.value.code == "lock_busy" and get_open_positions(db) == []


@modes
class TestSettingsAgainstABuy:
    def test_a_a_write_during_the_buy_waits_for_it(self, spawn: Any, mode: str) -> None:
        c = spawn(mode, "hold")
        c.at("locked")
        w = Background(lambda: set_bot_setting("mandate.max_notional_per_order", 1))
        assert w.running()
        c.go("locked")
        ended, out = c.result()
        assert out == "bought" and w.result() is None and w.at >= ended - 0.05
        assert get_bot_setting("mandate.max_notional_per_order") == 1
        c.go("next1")
        assert "exceeds mandate cap" in c.result(2)[1]

    def test_b_a_write_after_prepare_refuses_the_buy(
        self, spawn: Any, mode: str
    ) -> None:
        c = spawn(mode, "pause")
        c.at("prepared")
        set_bot_setting("mandate.max_notional_per_order", 99)
        c.go("prepared")
        assert "settings_changed" in c.result()[1] and c.sent == 0

    def test_c_a_write_that_cannot_get_the_lock_changes_nothing(
        self, spawn: Any, mode: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        c = spawn(mode, "hold")
        c.at("locked")
        before = bot_config._config_file().read_bytes()
        monkeypatch.setattr(bot_config, "SETTING_LOCK_WAIT", 0.1)
        with pytest.raises(LockTimeoutError, match="not changed"):
            set_bot_setting("mandate.max_notional_per_order", 1)
        assert bot_config._config_file().read_bytes() == before
        # d. what cannot change an order does not wait for one.
        set_bot_setting("scan.limit", 7)
        c.go("locked")
        assert c.result()[1] == "bought"


def _rounds(home: Path, n: int, step: Any) -> list[tuple[float, float]]:
    end = time.monotonic() + 40
    while not (home / "buys").exists() or not (home / "buys").read_text():
        assert time.monotonic() < end, "no BUY"
        time.sleep(0.01)
    rng = random.Random(1)
    for i in range(n):
        step(i)
        time.sleep(rng.random() * 0.01)
    (home / "stop").touch()
    return [tuple(json.loads(x)) for x in (home / "buys").read_text().splitlines()]


def test_200_kills_never_miss_a_buy(
    home: Path, spawn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[float] = []
    write = mandate.write_kill_file

    def timed(reason: str | None = None) -> None:
        write(reason)
        written.append(time.monotonic())

    monkeypatch.setattr(mandate, "write_kill_file", timed)
    spawn("loop")
    spans: list[tuple[float, float, float]] = []

    def step(i: int) -> None:
        written.clear()
        assert engage_kill_switch() is True
        confirmed = time.monotonic()
        time.sleep(0.004)
        spans.append((written[0], confirmed, time.monotonic()))
        release_kill_switch()

    ends = [t for t, _ in _rounds(home, 200, step)]
    assert len(ends) > 50, "the child must really be buying"
    for on, confirmed, resumed in spans:
        assert not [t for t in ends if confirmed < t < resumed]
        # Once the file is there, only the BUY already past its check completes.
        assert sum(on < t <= confirmed for t in ends) <= 1


def test_200_kills_writes_and_buys_together(home: Path, spawn: Any) -> None:
    """No deadlock, and no BUY on a value that a finished write had replaced."""
    spawn("loop")
    writes: list[tuple[float, float, float]] = []

    def step(i: int) -> None:
        value = 1000.0 + i

        def write() -> None:
            t = time.monotonic()
            set_bot_setting("mandate.max_notional_per_order", value)
            writes.append((t, time.monotonic(), value))

        w, k = Background(write), Background(engage_kill_switch)
        assert w.result() is None and k.result() is True
        release_kill_switch()

    buys = _rounds(home, 200, step)
    assert len(buys) > 50
    for ended, used in buys:
        done = [v for _, at, v in writes if at < ended]
        assert not done or used >= done[-1]


class TestKillFile:
    def test_a_config_write_does_not_clear_it(self, home: Path) -> None:
        get_bot_setting("scan.limit")  # this process has read the settings
        assert engage_kill_switch("news") is True
        set_bot_setting("scan.limit", 3)
        set_bot_setting("risk.max_drawdown", 0.1)
        assert kill_switch_on()
        assert json.loads((home / "KILL").read_text())["reason"] == "news"

    def test_it_works_while_config_json_cannot_be_read(self, home: Path) -> None:
        bot_config._config_file().write_text("{")
        assert engage_kill_switch() is True

    @pytest.mark.parametrize("content", ["", "nonsense"])
    def test_whatever_it_holds_it_is_on(self, home: Path, content: str) -> None:
        (home / "KILL").write_text(content)
        assert kill_switch_on()

    def test_it_is_on_when_it_cannot_be_looked_at(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def denied(*a: Any, **k: Any) -> Any:
            raise PermissionError("no")

        assert not kill_switch_on()
        monkeypatch.setattr(mandate.os, "lstat", denied)
        assert kill_switch_on()

    def test_resume_clears_the_file_and_the_old_setting(self, home: Path) -> None:
        set_bot_setting("mandate.kill_switch", True)
        engage_kill_switch()
        release_kill_switch()
        assert not kill_switch_on() and not (home / "KILL").exists()

    def test_resume_leaves_it_on_when_a_buy_holds_the_lock(self, home: Path) -> None:
        engage_kill_switch()
        with order_lock(1), pytest.raises(LockTimeoutError):
            release_kill_switch(wait=0.05)
        assert kill_switch_on()


class TestSettings:
    def test_every_setting_is_guarded_or_listed_as_not(self) -> None:
        guarded = {k for k in DEFAULT_SETTINGS if is_guarded(k)}
        assert guarded | UNGUARDED == set(DEFAULT_SETTINGS) and not guarded & UNGUARDED
        prefixes = (
            "paper.",
            "risk.",
            "mandate.",
            "autonomy.",
            "orders.",
            "review.",
            "research.",
        )
        assert {k for k in guarded if not k.startswith(prefixes)} == {"model"}
        assert {k for k in UNGUARDED if k.startswith(prefixes)} == {
            "mandate.kill_switch",
            "research.daily_limit",
            "research.max_llm_calls_per_day",
            "research.max_web_searches_per_day",
            "research.ab_fraction",
            "research.ab_read_every_days",
        }

    def test_two_processes_writing_different_settings_keep_both(
        self, home: Path
    ) -> None:
        get_bot_setting("scan.limit")
        env = {**os.environ, "PM_BOT_HOME": str(home)}
        code = "from pmbot.utils.bot_config import set_bot_setting as s\nfor i in range(1, 41): s({!r}, i)"
        ps = [
            subprocess.Popen([sys.executable, "-c", code.format(k)], env=env)
            for k in ("scan.limit", "runtime.scan_limit", "risk.max_positions")
        ]
        for i in range(1, 41):
            set_bot_setting("risk.max_per_category", i)
        assert [p.wait(30) for p in ps] == [0, 0, 0]
        for k in (
            "scan.limit",
            "runtime.scan_limit",
            "risk.max_positions",
            "risk.max_per_category",
        ):
            assert get_bot_setting(k) == 40, k

    def test_another_process_change_is_seen(self, home: Path) -> None:
        assert get_bot_setting("scan.limit") == 25
        bot_config._config_file().write_text('{"scan.limit": 9}')
        assert get_bot_setting("scan.limit") == 9
        bot_config._config_file().write_text("{")
        assert bot_config.config_problem()

    def test_pinned_settings_do_not_move(self, home: Path) -> None:
        with pinned_settings():
            set_bot_setting("scan.limit", 9)
            assert get_bot_setting("scan.limit") == 25
        assert get_bot_setting("scan.limit") == 9
        assert "mandate.kill_switch" not in guarded_settings()
