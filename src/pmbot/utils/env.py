"""Loads .env before anything reads os.environ. A .env in the current directory
wins over ~/.polymarket-bot/.env (handy for dev). Call load_env() once at startup."""

from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import load_dotenv

from .paths import app_path


def local_env_path() -> Path:
    return Path.cwd() / ".env"


def home_env_path() -> Path:
    return app_path(".env")


def load_env(override: bool = False) -> None:
    path = local_env_path() if local_env_path().exists() else home_env_path()
    if path.exists():
        load_dotenv(path, override=override)


_PK_RE = re.compile(r"(0x)?[0-9a-fA-F]{64}")


def private_key_problem() -> str | None:
    """Why POLYMARKET_PRIVATE_KEY is unusable, or None when it is unset or well-formed.
    Never includes the value itself."""
    pk = (os.environ.get("POLYMARKET_PRIVATE_KEY") or "").strip()
    if not pk or _PK_RE.fullmatch(pk):
        return None
    hint = (
        " (it still holds the env.example placeholder)" if "your" in pk.lower() else ""
    )
    return (
        f"POLYMARKET_PRIVATE_KEY is not a valid key{hint}: expected 0x + 64 hex characters. "
        "Live trading is disabled; research and paper trading still work. Fix it with `pmbot init` or remove the line."
    )


def has_trading_keys() -> bool:
    """True only for a well-formed private key: a placeholder or typo must not switch the bot to LIVE."""
    pk = (os.environ.get("POLYMARKET_PRIVATE_KEY") or "").strip()
    return bool(pk) and private_key_problem() is None


def is_paper_mode() -> bool:
    """PM_BOT_PAPER is set. See default_paper_mode() for the mode commands use."""
    return bool(
        re.fullmatch(r"(1|true|yes)", os.environ.get("PM_BOT_PAPER", ""), re.IGNORECASE)
    )


def default_paper_mode() -> bool:
    """The mode a command runs in unless --paper or --live says otherwise: paper
    when PM_BOT_PAPER is set, and also when there is no usable private key. Without
    a wallet the bot is research + paper only, so it must not offer live orders."""
    return is_paper_mode() or not has_trading_keys()
