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


def is_valid_private_key(pk: str) -> bool:
    return bool(_PK_RE.fullmatch(pk.strip()))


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


_TRUE_RE = re.compile(r"(1|true|yes)", re.IGNORECASE)


def _env_true(name: str) -> bool:
    return bool(_TRUE_RE.fullmatch(os.environ.get(name, "").strip()))


def is_paper_mode() -> bool:
    """PM_BOT_PAPER is set. See default_paper_mode() for the mode commands use."""
    return _env_true("PM_BOT_PAPER")


def is_live_opt_in() -> bool:
    """PM_BOT_LIVE is set: the user chose live trading as the default."""
    return _env_true("PM_BOT_LIVE")


def default_paper_mode() -> bool:
    """The mode a command runs in unless --paper or --live says otherwise.

    Live is opt-in: it needs PM_BOT_LIVE=true and a usable private key, and
    PM_BOT_PAPER=true still wins. A configured key alone never makes orders live,
    so a key added for `sync` or `portfolio --live` cannot turn every later
    `buy` into a real-money order."""
    return is_paper_mode() or not is_live_opt_in() or not has_trading_keys()


def live_opt_in_notice() -> str | None:
    """Why commands default to paper although a usable key is configured, or None.
    Shown so a user who expected live (e.g. a pre-opt-in setup with
    PM_BOT_PAPER=false) is not surprised by paper fills."""
    if not has_trading_keys() or is_paper_mode() or is_live_opt_in():
        return None
    return (
        "PAPER mode: live trading is opt-in. Pass --live for one command, or set "
        "PM_BOT_LIVE=true in your .env (`pmbot init`) to make live the default."
    )
