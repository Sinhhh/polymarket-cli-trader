#!/usr/bin/env python3
"""Warn on a pull request that touches code where a mistake costs money, or the guards
themselves. It never fails the build: it tells the person who merges where to look.

Usage: python scripts/protected_paths.py <base ref>
"""

from __future__ import annotations

import subprocess
import sys

PROTECTED = (
    "src/pmbot/trading/",
    "src/pmbot/risk/",
    "src/pmbot/autonomy/",
    "src/pmbot/research/",  # prompts: a change ends the strategy version
    "src/pmbot/db/schema.py",
    ".claude/settings.json",
    ".claude/hooks/",
    ".github/",
    "scripts/",
)


def flagged(changed: list[str]) -> list[str]:
    return [path for path in changed if path.startswith(PROTECTED)]


def main(base: str) -> int:
    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    for path in flagged(diff.stdout.splitlines()):
        print(
            f"::warning file={path}::Protected path, read this change closely before merging."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
