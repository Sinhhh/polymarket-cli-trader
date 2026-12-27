"""The verification driver: its journeys pass on the code as it is, and each one
catches a bug planted in a copy of the source. A journey that no longer catches its
bug proves nothing, so that fails here."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = Path(os.environ.get("PMBOT_VERIFY_SRC", ROOT / "src"))

_spec = importlib.util.spec_from_file_location("verify_pmbot", ROOT / "scripts" / "verify_pmbot.py")
assert _spec and _spec.loader
verify = importlib.util.module_from_spec(_spec)
sys.modules["verify_pmbot"] = verify
_spec.loader.exec_module(verify)

# (journey, file, code as it is, the bug)
BUGS: list[tuple[str, str, str, str]] = [
    ("discovery", "cli/json_out.py", '"MarketNotFoundError": "NOT_FOUND",', ""),
    # The worst ask taken for the best: the slippage cap then lets too much through.
    ("paper_trade", "polymarket/normalize.py", 'parse(_get(b, "asks")), key=lambda x: x.price', 'parse(_get(b, "asks")), key=lambda x: -x.price'),
    ("paper_trade", "trading/fees.py", "(price * (1.0 - price))", "(1.0 - price)"),
    ("refusals", "cli/dispatch.py", "        if not a.yes:\n            if not ctx.interactive:", "        if not a.yes and ctx.interactive:\n            if not ctx.interactive:"),
    ("kill_switch", "risk/mandate.py", "    if kill_switch_on():", "    if False:"),
    ("settings", "risk/mandate.py", "if notional > max_notional + 1e-9:", "if notional > max_notional + 1e9:"),
    ("settlement", "trading/ledger.py", 'p["shares"] * (payout_held - p["avg_price"])', 'p["shares"] * (payout_held + p["avg_price"])'),
    ("confirmation", "cli/prompt.py", "return not default_no", "return default_no"),
    ("repl", "cli/repl.py", 'line.removeprefix("/")', "line"),
]


def test_every_journey_has_a_planted_bug() -> None:
    assert {name for name, *_ in BUGS} == set(verify.JOURNEYS)


@pytest.mark.parametrize("name", list(verify.JOURNEYS))
def test_the_journey_passes(name: str, tmp_path: Path) -> None:
    failed = verify.run_journeys([name], SRC, tmp_path)
    assert not failed, (tmp_path / f"{name}.txt").read_text("utf-8")


@pytest.mark.parametrize(("name", "rel", "good", "bad"), BUGS)
def test_the_journey_catches_its_bug(name: str, rel: str, good: str, bad: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify, "TIMEOUT", 20.0)  # some of these bugs leave the terminal waiting
    src = tmp_path / "src"
    shutil.copytree(SRC, src, ignore=shutil.ignore_patterns("__pycache__"))
    target = src / "pmbot" / rel
    code = target.read_text("utf-8")
    assert code.count(good) == 1, f"{rel} changed: plant this bug somewhere else"
    target.write_text(code.replace(good, bad), "utf-8")
    assert verify.run_journeys([name], src, tmp_path) == [name]
    # Caught by a check, not by a program that no longer starts.
    log = (tmp_path / f"{name}.txt").read_text("utf-8")
    assert "Traceback" not in log and "\nFAIL: " in log, log


def test_the_caller_s_keys_and_env_file_stay_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0x" + "1" * 64)
    monkeypatch.setenv("PM_BOT_LIVE", "true")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("PM_BOT_LIVE=true\n", "utf-8")
    _, where = verify.Session(tmp_path / "home")._start()
    assert not {"POLYMARKET_PRIVATE_KEY", "PM_BOT_LIVE"} & set(where["env"])
    assert where["cwd"] == tmp_path / "home"


def test_the_real_data_folder_is_refused() -> None:
    with pytest.raises(SystemExit):
        verify.main(["cli", "--home", str(Path.home() / ".polymarket-bot"), "--", "portfolio"])
