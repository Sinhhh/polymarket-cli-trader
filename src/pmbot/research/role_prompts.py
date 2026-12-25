"""Prompts and output schemas of the two extra research roles (roadmap v0.9 §3).

The researcher keeps the single-mode prompt (research/prompt.py) unchanged, so a
difference between the modes comes from the roles, not from a changed
researcher. Neither schema below has a probability field. No prompt here gets
the market price or forecast memory: the inputs are the ResearchSubject (which
has no price) and, for the reviewer, the researcher's own answer."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ..llm.untrusted import RULE, block
from .prompt import research_user_prompt
from .types import (
    COUNTER_KINDS,
    RESOLUTION_KINDS,
    SEVERITIES,
    STRENGTHS,
    ResearchOutput,
    ResearchSubject,
)

ADVERSARIAL_MAX_SEARCHES = 4

RESOLUTION_SYSTEM_PROMPT = (
    """You are a resolution analyst for prediction markets. You do not forecast and you never give a probability.

Your only job: read the market's question, its resolution criteria, its resolution source and its dates, and flag what could make the market resolve differently from what a reader of the question would expect. Use these kinds:
- ambiguous_wording: the resolution conditions can reasonably be read more than one way.
- unverified_condition: the outcome depends on a condition or fact the rules assume but nobody has checked, or that cannot be checked from the stated source.
- oracle_or_dispute_risk: the resolution source, the timing or the process makes a wrong, late or disputed resolution plausible.
- question_mismatch: what the market actually resolves on differs from the question as worded (for example it resolves on an official announcement, not the event itself, or on a narrower or wider condition).

For each flag give a severity (low, medium, high), a short detail, and quote the passage of the rules it refers to (an empty string if the issue is something the rules omit). Flag only real issues; return an empty list when the rules are clear. Do not discuss how likely YES is.

"""
    + RULE
    + "\nReturn only the requested JSON object."
)


def resolution_user_prompt(s: ResearchSubject, today: datetime | None = None) -> str:
    base = research_user_prompt(s, today).rsplit("\n\n", 1)[0]
    return (
        base
        + "\n\nList the resolution risk flags for this market (possibly none) and a one-paragraph summary of how it resolves."
    )


ADVERSARIAL_SYSTEM_PROMPT = (
    """You are an adversarial reviewer of a prediction-market forecast. You do not produce your own probability and you never give one.

You are shown the forecaster's answer. Your only job is to find what argues against it, using these kinds:
- counter_evidence: specific evidence pointing the other way. Search for it; cite the URL you found it at.
- weak_assumption: an assumption the forecast rests on that may not hold.
- failure_condition: a concrete condition under which the forecast would be wrong.
- unresolved_counterargument: an argument against the forecast that the forecaster did not answer.

For each item give a strength (weak, moderate, strong) and a short detail. Give source_url only for evidence you actually found in your search, otherwise null; never invent a URL. Do not repeat points the forecaster already weighed unless you have something new on them. Return an empty list if you find nothing of substance.

"""
    + RULE
    + "\nReturn only the requested JSON object."
)


def _forecast_view(out: ResearchOutput) -> str:
    """The researcher's answer as the reviewer sees it. Built field by field from
    the researcher's output, which holds no market price."""
    lines = [
        f"Forecast: probability of YES = {out.probability_yes:.2f}",
        f"Confidence: {out.confidence}; evidence grade: {out.evidence_grade}",
    ]
    if out.probability_low is not None and out.probability_high is not None:
        lines.append(
            f"Plausible range: {out.probability_low:.2f}–{out.probability_high:.2f}"
        )
    lines += [f"Base rate: {out.base_rate}", f"Rationale: {out.summary}"]
    if out.drivers:
        lines.append("Drivers:")
        lines += [f"- ({d.direction}, {d.impact}) {d.claim}" for d in out.drivers]
    if out.invalidation:
        lines.append("What the forecaster says would make it wrong:")
        lines += [f"- {i}" for i in out.invalidation]
    if out.sources:
        lines.append("Sources the forecaster cited:")
        lines += [f"- {src.title} — {src.url}" for src in out.sources]
    return "\n".join(lines)


def adversarial_user_prompt(
    s: ResearchSubject, out: ResearchOutput, today: datetime | None = None
) -> str:
    base = research_user_prompt(s, today or datetime.now(UTC)).rsplit("\n\n", 1)[0]
    return (
        base
        + "\n\nThe forecaster's answer:\n"
        + block("forecaster", _forecast_view(out))
        + "\n\nList the strongest counter-evidence, weak assumptions, failure conditions and unresolved counterarguments (possibly none), and a one-paragraph summary."
    )


def adversarial_queries(s: ResearchSubject) -> list[str]:
    q = s.event_title or s.question
    return [f"{q} evidence against", f"{s.question} unlikely reasons"]


_STR: dict[str, Any] = {"type": "string"}

RESOLUTION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["flags", "summary"],
    "properties": {
        "flags": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "severity", "detail", "quote"],
                "properties": {
                    "kind": {"type": "string", "enum": list(RESOLUTION_KINDS)},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "detail": _STR,
                    "quote": {
                        **_STR,
                        "description": "The passage of the rules it refers to, or an empty string",
                    },
                },
            },
        },
        "summary": {**_STR, "description": "How the market resolves, in one paragraph"},
    },
}

ADVERSARIAL_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "summary"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "strength", "detail", "source_url"],
                "properties": {
                    "kind": {"type": "string", "enum": list(COUNTER_KINDS)},
                    "strength": {"type": "string", "enum": list(STRENGTHS)},
                    "detail": _STR,
                    "source_url": {
                        "type": ["string", "null"],
                        "description": "URL where the counter-evidence was found in your search; null otherwise",
                    },
                },
            },
        },
        "summary": _STR,
    },
}
