"""The confirm hook and the protected-path warning. Standard library only."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".claude" / "hooks" / "guard.py"


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"factory_{path.stem}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "command",
    [
        "pmbot buy some-market yes 10",
        ".venv/bin/pmbot sell some-market yes 10",
        "polymarket-bot cancel --all",
        "pmbot buy m yes 10 --paper --live",
        "cd /tmp && PM_BOT_LIVE=true pmbot analyze m",
        "python -m pmbot.cli.main buy m yes 10",
        "uv run pmbot resume",
        "timeout 60 pmbot analyze m --yes",
        "bash -c 'pmbot buy m yes 10'",
        "echo 'buy m yes 10' | pmbot",
        "pmbot config risk.max_order_usd 5000",
        "pmbot init",
        "pmbot analyze m --live",
        "cat .env",
        "rm ~/.polymarket-bot/KILL",
        "export POLYMARKET_PRIVATE_KEY=x",
        "pmbot buy 'unclosed",
        "for m in a b; do pmbot buy $m yes 1; done",
        "if true; then pmbot sell m yes 1; fi",
        "! pmbot buy m yes 1",
        "poetry run pmbot buy m yes 1",
        "echo $(pmbot buy m yes 1)",
        "pmbot approve --amount 200",
        "pmbot approve --amount=200",
        "pmbot approve --revoke",
        "python -m pmbot.cli.main --revoke approve",
        "bash -c 'pmbot approve --amount 5'",
    ],
)
def test_the_hook_asks_before(command: str) -> None:
    assert _load(HOOK).bash_reason(command), command


@pytest.mark.parametrize(
    "command",
    [
        "pmbot search election",
        "pmbot help buy",
        "pmbot help approve",
        "pmbot approve",
        "pmbot approve --json",
        "pmbot buy m yes 10 --paper",
        "pmbot kill stop now",
        "python3 scripts/verify_pmbot.py cli --home /tmp/h -- buy will-it-rain 10 yes --paper --yes",
        "pmbot config",
        "pmbot portfolio",
        "ls src/pmbot",
        "grep -rn buy src/pmbot",
        "cat env.example src/pmbot/utils/env.py",
        "pytest tests/test_kill_switch.py",
        "git commit -m 'sell side'",
    ],
)
def test_the_hook_stays_quiet_for(command: str) -> None:
    assert _load(HOOK).bash_reason(command) is None, command


@pytest.mark.parametrize(
    ("path", "asks"),
    [
        ("/r/.env", True),
        ("/r/.env.local", True),
        ("/h/.polymarket-bot/config.json", True),
        ("/r/.env.example", False),
        ("/r/env.example", False),
        ("/r/src/pmbot/utils/env.py", False),
    ],
)
def test_the_hook_on_files(path: str, asks: bool) -> None:
    assert bool(_load(HOOK).file_reason(path)) is asks


def _run_hook(payload: dict[str, object]) -> str:
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_the_hook_speaks_the_protocol() -> None:
    out = json.loads(
        _run_hook({"tool_name": "Bash", "tool_input": {"command": "pmbot buy m yes 1"}})
    )
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert _run_hook({"tool_name": "Bash", "tool_input": {"command": "ls"}}) == ""
    assert _run_hook({"tool_name": "Edit", "tool_input": {"file_path": "/r/.env"}})


def test_the_settings_run_the_hook() -> None:
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text("utf-8"))
    (entry,) = settings["hooks"]["PreToolUse"]
    assert set(entry["matcher"].split("|")) == {"Bash", "Read", "Edit", "Write"}
    assert "guard.py" in entry["hooks"][0]["command"]


def test_protected_paths_are_flagged() -> None:
    flagged = _load(ROOT / "scripts" / "protected_paths.py").flagged
    changed = [
        "src/pmbot/trading/orders.py",
        "src/pmbot/risk/gate.py",
        "src/pmbot/research/prompt.py",
        ".claude/hooks/guard.py",
        "README.md",
        "src/pmbot/utils/fmt.py",
        "tests/test_fees.py",
    ]
    assert flagged(changed) == changed[:4]
