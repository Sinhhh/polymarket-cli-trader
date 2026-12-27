"""0.13.2: the cycle's first two reads wait out a short network failure."""

from __future__ import annotations

import time
from types import SimpleNamespace as NS
from typing import Any

import httpx
import pytest
from polymarket.errors import TransportError, UnexpectedResponseError

import pmbot.commands.run as run_mod
import pmbot.eval.settle as settle
import pmbot.polymarket.public as public
import pmbot.utils.network as network
from pmbot.autonomy import steps
from pmbot.db import create_db
from pmbot.ops import clock
from pmbot.utils.bot_config import set_bot_setting


@pytest.fixture
def db() -> Any:
    return create_db(":memory:")


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    out: list[float] = []
    monkeypatch.setattr(network, "sleep", out.append)
    return out


def failing(times: int, error: Exception, answer: Any) -> Any:
    left = [times]

    def fn(*_: Any, **__: Any) -> Any:
        if left[0]:
            left[0] -= 1
            raise error
        return answer() if callable(answer) else answer

    return fn


@pytest.fixture
def gamma(db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Gamma fails `times` times, then answers with no closed market."""
    monkeypatch.setattr(settle, "_forecast_markets_without_resolution", lambda _: ["1"])

    def use(times: int, error: Exception) -> None:
        page = NS(first_page=lambda: NS(items=[]))
        public.set_public_client_for_tests(
            NS(list_markets=failing(times, error, lambda: page))
        )

    yield use
    public.set_public_client_for_tests(None)


RESET = TransportError("[Errno 104] Connection reset by peer")


def test_settlements_wait_out_a_reset(
    db: Any, gamma: Any, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    gamma(2, RESET)
    monkeypatch.setattr(run_mod, "_preflight", lambda _: None)
    r = run_mod.run_cycle(db, steps=[("settlements", run_mod.step_settlements)])
    assert r.status == "ok" and waits == [5, 15]
    assert r.steps[0].counts["network_retries"] == 2


def test_settlements_give_up_after_the_third_try(
    db: Any, gamma: Any, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    gamma(3, RESET)
    monkeypatch.setattr(run_mod, "_preflight", lambda _: None)
    r = run_mod.run_cycle(db, steps=[("settlements", run_mod.step_settlements)])
    assert r.status == "partial" and waits == [5, 15]
    assert "reset by peer" in str(r.steps[0].error)
    assert "3 tries" in str(r.steps[0].error)


@pytest.mark.parametrize(
    "error", [UnexpectedResponseError("odd shape"), ValueError("bug")]
)
def test_an_answer_that_is_wrong_is_not_asked_for_again(
    db: Any, gamma: Any, waits: list[float], error: Exception
) -> None:
    gamma(1, error)
    with pytest.raises(RuntimeError):
        run_mod.step_settlements(db)
    assert waits == []


def test_a_command_typed_by_hand_does_not_wait(
    db: Any, gamma: Any, waits: list[float]
) -> None:
    gamma(1, RESET)
    with pytest.raises(RuntimeError):
        settle.sync_settlements(db)
    assert waits == []


@pytest.mark.parametrize(
    "error", [TimeoutError("no answer in 5s"), httpx.ConnectError("reset")]
)
def test_the_clock_is_asked_again(
    db: Any, waits: list[float], monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    set_bot_setting("autonomy.paper", True)
    monkeypatch.setattr(
        clock, "exchange_time", failing(2, error, lambda: time.time() + 60)
    )
    ctx = steps.begin_cycle(1)
    out = steps.step_reconcile(db)
    assert waits == [5, 15] and out["network_retries"] == 2
    assert "clock_unread" not in out
    assert "clock" in (steps.degraded_reason(db, ctx) or "")  # still checked


def test_a_clock_that_never_answers_stays_a_warning(
    db: Any, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    set_bot_setting("autonomy.paper", True)
    monkeypatch.setattr(clock, "exchange_time", failing(9, TimeoutError("x"), 0))
    steps.begin_cycle(1)
    out = steps.step_reconcile(db)
    assert waits == [5, 15] and out["clock_unread"] == 1
    assert "3 tries" in str(out["warning"])


def test_no_retry_is_counted_when_all_is_well(
    db: Any, gamma: Any, waits: list[float]
) -> None:
    gamma(0, RESET)
    set_bot_setting("autonomy.paper", True)
    steps.begin_cycle(1)
    assert "network_retries" not in steps.step_reconcile(db)
    assert "network_retries" not in run_mod.step_settlements(db)
    assert waits == []
