"""What was running when an event was recorded: strategy version, content hashes
of the research prompt and output schema, the package version, and the active
settings. Hashes are computed from the content, so an edit to the prompt or the
schema shows up without anyone remembering to bump a number."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from functools import lru_cache
from importlib import metadata
from typing import Any

from ..utils.bot_config import DEFAULT_SETTINGS, get_bot_setting

# Bump when decision logic changes (sizing, gates, review rules) in a way that
# makes old decisions incomparable with new ones. v4.1 reads categories and crypto
# price markets from the tags (docs/roadmap/p3-evidence-plan-2.md §9); the rest is
# v4.0, frozen in roadmap v0.11.1 §10.3. tests/test_replay.py holds the decisions of both.
STRATEGY_VERSION = "v4.1"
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
    from ..llm import untrusted
    from ..research.prompt import (
        RESEARCH_SYSTEM_PROMPT,
        evidence_block,
        research_user_prompt,
    )

    try:
        template = "\n".join(
            [inspect.getsource(f) for f in (research_user_prompt, evidence_block)]
            + [untrusted.source()]
        )
    except (OSError, TypeError):
        template = ""
    return _h(RESEARCH_SYSTEM_PROMPT + "\n" + template)


@lru_cache(maxsize=1)
def search_hash() -> str:
    """What pmbot asks Tavily and which results it leaves out: the evidence a
    forecast is made on, so a change makes forecasts incomparable."""
    from ..research import anchoring, crowd_text
    from ..research import web_search as ws

    try:
        src = "\n".join(
            inspect.getsource(f)
            for f in (
                ws.tavily_search,
                ws.research_queries,
                ws.carries_crowd_price,
                ws.gather,
                crowd_text,
            )
        )
    except (OSError, TypeError):
        src = ""
    values = (
        ws.CROWD_SITES,
        ws.MIN_SLUG,
        ws.LATEST,
        ws.RESULTS_PER_QUERY,
        ws.MAX_RESULTS,
        anchoring._VENUES,
        crowd_text.READ_CHARS,
        # Every pattern of the rule, those it takes from anchoring included.
        [
            (name, p.pattern, p.flags)
            for name, p in sorted(vars(crowd_text).items())
            if isinstance(p, re.Pattern)
        ],
    )
    return _h(f"{src}\n{values!r}")


@lru_cache(maxsize=2)
def role_prompt_hash(role: str) -> str:
    """Hash of one extra research role: system prompt, user template and output
    schema together (roadmap v0.9 §6). Both role prompts are built on the
    researcher's user template, so its source is part of each hash."""
    from ..llm import untrusted
    from ..research import role_prompts as rp
    from ..research.prompt import evidence_block, research_user_prompt

    parts: tuple[str, Any, dict[str, Any]]
    if role == "resolution":
        parts = (
            rp.RESOLUTION_SYSTEM_PROMPT,
            rp.resolution_user_prompt,
            rp.RESOLUTION_JSON_SCHEMA,
        )
    elif role == "adversarial":
        parts = (
            rp.ADVERSARIAL_SYSTEM_PROMPT,
            rp.adversarial_user_prompt,
            rp.ADVERSARIAL_JSON_SCHEMA,
        )
    else:
        raise ValueError(f"unknown research role {role!r}")
    system, template, schema = parts
    try:
        src = inspect.getsource(template) + inspect.getsource(research_user_prompt)
        src += inspect.getsource(evidence_block) + untrusted.source()
        if role == "adversarial":
            src += inspect.getsource(rp._forecast_view) + inspect.getsource(
                rp.adversarial_queries
            )
    except (OSError, TypeError):
        src = ""
    return _h(f"{system}\n{src}\n{json.dumps(schema, sort_keys=True)}")


def role_hashes() -> dict[str, str]:
    """Every hash a roles report depends on: the researcher's (the single-mode
    prompt), each extra role's, and the policy table's."""
    from ..research.role_policy import policy_hash

    return {
        "researcher": prompt_hash(),
        "resolution": role_prompt_hash("resolution"),
        "adversarial": role_prompt_hash("adversarial"),
        "policy": policy_hash(),
    }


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
