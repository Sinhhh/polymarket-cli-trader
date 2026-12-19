"""What was running when an event was recorded: strategy version, content hashes
of the research prompt and output schema, the package version, and the active
settings. Hashes are computed from the content, so an edit to the prompt or the
schema shows up without anyone remembering to bump a number."""

from __future__ import annotations

import hashlib
import inspect
import json
from functools import lru_cache
from importlib import metadata
from typing import Any

from ..utils.bot_config import DEFAULT_SETTINGS, get_bot_setting

# Bump when decision logic changes (sizing, gates, review rules) in a way that
# makes old decisions incomparable with new ones.
STRATEGY_VERSION = "v3.1"
EVENT_SCHEMA_VERSION = 1

# Settings that shape a sizing/gate decision, or a review action.
DECISION_SETTING_PREFIXES = ("risk.", "mandate.", "research.")
REVIEW_SETTING_PREFIXES = (
    "review.",
    "research.max_range_width",
    "research.max_price_move",
)


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


@lru_cache(maxsize=1)
def prompt_hash() -> str:
    from ..research.prompt import RESEARCH_SYSTEM_PROMPT, research_user_prompt

    try:
        template = inspect.getsource(research_user_prompt)
    except (OSError, TypeError):
        template = ""
    return _h(RESEARCH_SYSTEM_PROMPT + "\n" + template)


@lru_cache(maxsize=1)
def schema_hash() -> str:
    from ..research.types import RESEARCH_JSON_SCHEMA

    return _h(json.dumps(RESEARCH_JSON_SCHEMA, sort_keys=True))


@lru_cache(maxsize=1)
def pmbot_version() -> str:
    try:
        return metadata.version("polymarket-trading-bot-cli")
    except metadata.PackageNotFoundError:
        return "unknown"


def version_info() -> dict[str, str]:
    return {
        "strategy": STRATEGY_VERSION,
        "pmbot": pmbot_version(),
        "prompt_hash": prompt_hash(),
        "schema_hash": schema_hash(),
    }


def config_snapshot(prefixes: tuple[str, ...]) -> dict[str, Any]:
    """Current values of the settings whose key starts with one of the prefixes.
    Settings hold thresholds only — no credentials live in config.json."""
    return {
        k: get_bot_setting(k)
        for k in sorted(DEFAULT_SETTINGS)
        if k.startswith(prefixes)
    }


def config_hash(snapshot: dict[str, Any]) -> str:
    return _h(json.dumps(snapshot, sort_keys=True, default=str))
