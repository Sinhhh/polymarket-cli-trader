from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from .types import PMBOT_SET_FIELDS, ResearchOutput

_P_MIN, _P_MAX = 0.01, 0.99


def _prob(v: Any, field: str) -> float | None:
    """A probability given as 0–1 or as a percent (1 < v ≤ 100). None stays None.
    Anything else — a bool, a string, a value above 100 — is an invalid answer."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int | float):
        raise ValueError(
            f"Research output failed validation: {field} is not a number ({v!r})"
        )
    if 1 < v <= 100:
        return v / 100
    if v < 0 or v > 100:
        raise ValueError(
            f"Research output failed validation: {field} out of range ({v!r})"
        )
    return float(v)


def normalize_research_raw(raw: dict[str, Any]) -> dict[str, Any]:
    """Fix the answer's numbers before validation, noting each fix.

    Only probability_yes is clamped to 0.01–0.99 (an extreme forecast is never
    actionable); range ends and method estimates keep the full 0–1 scale."""
    notes: list[str] = []
    out = dict(raw)
    # Fields pmbot sets itself: a provider's answer may not set them.
    for k in PMBOT_SET_FIELDS:
        out.pop(k, None)

    p = _prob(out.get("probability_yes"), "probability_yes")
    if p is not None:
        out["probability_yes"] = min(_P_MAX, max(_P_MIN, p))

    if isinstance(out.get("method_estimates"), list):
        fixed = []
        for m in out["method_estimates"]:
            if isinstance(m, dict) and "probability" in m:
                m = {
                    **m,
                    "probability": _prob(
                        m["probability"], "method_estimates.probability"
                    ),
                }
            fixed.append(m)
        out["method_estimates"] = fixed

    low = _prob(out.get("probability_low"), "probability_low")
    high = _prob(out.get("probability_high"), "probability_high")
    if (low is None) != (high is None):
        notes.append("Incomplete probability range (one end missing) — range dropped")
        low = high = None
    if low is not None and high is not None:
        if low > high:
            low, high = high, low
            notes.append("Probability range ends were reversed — swapped")
        p_now = out.get("probability_yes")
        if isinstance(p_now, float) and not (low <= p_now <= high):
            low, high = min(low, p_now), max(high, p_now)
            notes.append(
                "Probability range did not contain the estimate — widened to include it"
            )
    out["probability_low"], out["probability_high"] = low, high
    out["normalization_notes"] = notes
    return out


def extract_json_object(text: str) -> dict[str, Any]:
    """The JSON object in a provider's answer. Tolerates prose or code fences
    around it (some OpenAI-compatible providers ignore JSON mode)."""
    trimmed = text.strip()
    start, end = trimmed.find("{"), trimmed.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"Research provider returned no JSON object: {trimmed[:200]}")
    try:
        raw: Any = json.loads(trimmed[start : end + 1])
    except json.JSONDecodeError as err:
        raise ValueError(f"Research provider returned invalid JSON: {err}") from err
    if not isinstance(raw, dict):
        raise ValueError("Research provider returned JSON that is not an object")
    return raw


def parse_research_json(text: str) -> ResearchOutput:
    """Parse and validate a provider's research answer."""
    raw = extract_json_object(text)
    try:
        return ResearchOutput.model_validate(normalize_research_raw(raw))
    except ValidationError as err:
        raise ValueError(
            f"Research output failed validation: {str(err)[:300]}"
        ) from err
