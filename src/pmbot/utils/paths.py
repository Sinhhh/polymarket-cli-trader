"""All user data lives under ~/.polymarket-bot (override with PM_BOT_HOME, which
tests use to stay off the real directory). Always build paths with app_path()."""

from __future__ import annotations

import os
from pathlib import Path


def app_home() -> Path:
    return Path(os.environ.get("PM_BOT_HOME") or Path.home() / ".polymarket-bot")


def app_path(*parts: str) -> Path:
    return app_home().joinpath(*parts)


def ensure_app_home() -> Path:
    home = app_home()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    return home
