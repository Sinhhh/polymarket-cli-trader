#!/usr/bin/env python3
"""The one check command, for a developer and for CI: `.venv/bin/python scripts/check.py`.

Every step runs even after a failure, so one run reports everything that is wrong.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
STEPS: list[tuple[str, list[str]]] = [
    (
        "lint (ruff)",
        [PY, "-m", "ruff", "check", "src", "tests", "scripts", ".claude/hooks"],
    ),
    ("type-check (mypy)", [PY, "-m", "mypy", "src"]),
    ("tests (pytest)", [PY, "-m", "pytest", "-q"]),
    ("CLI smoke test", [PY, "-m", "pmbot.cli.main", "--version"]),
]


def _call(argv: list[str]) -> int:
    try:
        return subprocess.run(argv, cwd=ROOT).returncode
    except FileNotFoundError:
        print(f"not found: {argv[0]}")
        return 127


def run(
    steps: list[tuple[str, list[str]]] = STEPS, call: Callable[[list[str]], int] = _call
) -> int:
    failed = []
    for name, argv in steps:
        print(f"\n== {name}", flush=True)
        if call(argv) != 0:
            failed.append(name)
    print(f"\nFAILED: {', '.join(failed)}" if failed else "\nAll checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
