"""The verification driver: its journeys pass on the code as it is, and each one
catches a bug planted in a copy of the source. A journey that no longer catches its
bug proves nothing, so that fails here."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = Path(os.environ.get("PMBOT_VERIFY_SRC", ROOT / "src"))

_spec = importlib.util.spec_from_file_location(
    "verify_pmbot", ROOT / "scripts" / "verify_pmbot.py"
)
assert _spec and _spec.loader
verify = importlib.util.module_from_spec(_spec)
sys.modules["verify_pmbot"] = verify
_spec.loader.exec_module(verify)

# (journey, file, code as it is, the bug)
BUGS: list[tuple[str, str, str, str]] = [
    ("discovery", "cli/json_out.py", '"MarketNotFoundError": "NOT_FOUND",', ""),
    # The worst ask taken for the best: the slippage cap then lets too much through.
    (
        "paper_trade",
        "polymarket/normalize.py",
        'parse(_get(b, "asks")), key=lambda x: x.price',
        'parse(_get(b, "asks")), key=lambda x: -x.price',
    ),
    ("paper_trade", "trading/fees.py", "(price * (1.0 - price))", "(1.0 - price)"),
    (
        "refusals",
        "cli/dispatch.py",
        "        if not a.yes:\n            if not ctx.interactive:",
        "        if not a.yes and ctx.interactive:\n            if not ctx.interactive:",
    ),
    ("kill_switch", "risk/mandate.py", "    if kill_switch_on():", "    if False:"),
    (
        "settings",
        "risk/mandate.py",
        "if notional > max_notional + 1e-9:",
        "if notional > max_notional + 1e9:",
    ),
    (
        "settlement",
        "trading/ledger.py",
        'p["shares"] * (payout_held - p["avg_price"])',
        'p["shares"] * (payout_held + p["avg_price"])',
    ),
    ("confirmation", "cli/prompt.py", "return not default_no", "return default_no"),
    ("repl", "cli/repl.py", 'line.removeprefix("/")', "line"),
]


def test_every_journey_has_a_planted_bug() -> None:
    assert {name for name, *_ in BUGS} == set(verify.JOURNEYS)


def _run(folder: Path, name: str, bug: tuple[str, str, str] | None) -> tuple[bool, str]:
    """One journey, on the source or on a copy with this bug: (passed, transcript)."""
    src = SRC
    if bug:
        rel, good, bad = bug
        src = folder / "src"
        shutil.copytree(SRC, src, ignore=shutil.ignore_patterns("__pycache__"))
        code = (src / "pmbot" / rel).read_text("utf-8")
        assert code.count(good) == 1, f"{rel} changed: plant this bug somewhere else"
        (src / "pmbot" / rel).write_text(code.replace(good, bad), "utf-8")
    failed = verify.run_journeys([name], src, folder)
    return not failed, (folder / f"{name}.txt").read_text("utf-8")


@pytest.fixture(scope="module")
def runs(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[dict[Any, Future[tuple[bool, str]]]]:
    """Every run at once: each is a series of processes, and one by one takes minutes."""
    jobs: list[tuple[str, tuple[str, str, str] | None]] = [
        (name, None) for name in verify.JOURNEYS
    ]
    jobs += [(name, (rel, good, bad)) for name, rel, good, bad in BUGS]
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        yield {
            job: pool.submit(_run, tmp_path_factory.mktemp(job[0]), *job)
            for job in jobs
        }


@pytest.mark.parametrize("name", list(verify.JOURNEYS))
def test_the_journey_passes(
    name: str, runs: dict[Any, Future[tuple[bool, str]]]
) -> None:
    passed, log = runs[name, None].result()
    assert passed, log


@pytest.mark.parametrize(("name", "rel", "good", "bad"), BUGS)
def test_the_journey_catches_its_bug(
    name: str, rel: str, good: str, bad: str, runs: dict[Any, Future[tuple[bool, str]]]
) -> None:
    passed, log = runs[name, (rel, good, bad)].result()
    assert not passed, log
    # Caught by a check, not by a program that no longer starts.
    assert "Traceback" not in log and "\nFAIL: " in log, log


def test_the_caller_s_keys_and_env_file_stay_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0x" + "1" * 64)
    monkeypatch.setenv("PM_BOT_LIVE", "true")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("PM_BOT_LIVE=true\n", "utf-8")
    _, where = verify.Session(tmp_path / "home")._start()
    assert not {"POLYMARKET_PRIVATE_KEY", "PM_BOT_LIVE"} & set(where["env"])
    assert where["cwd"] == tmp_path / "home"


def test_the_real_data_folder_is_refused() -> None:
    with pytest.raises(SystemExit):
        verify.main(
            ["cli", "--home", str(Path.home() / ".polymarket-bot"), "--", "portfolio"]
        )
