from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from .types import ResearchOutput


def parse_research_json(text: str) -> ResearchOutput:
    """Parse and validate a provider's JSON answer. Tolerates prose or code fences
    around the object (some OpenAI-compatible providers ignore JSON mode)."""
    trimmed = text.strip()
    start, end = trimmed.find("{"), trimmed.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"Research provider returned no JSON object: {trimmed[:200]}")
    try:
        raw: Any = json.loads(trimmed[start : end + 1])
    except json.JSONDecodeError as err:
        raise ValueError(f"Research provider returned invalid JSON: {err}") from err
    # Convert a probability given in percent (e.g. 62) before validating.
    if isinstance(raw, dict):
        p = raw.get("probability_yes")
        if isinstance(p, int | float) and not isinstance(p, bool) and 1 < p <= 100:
            raw["probability_yes"] = p / 100
    try:
        out = ResearchOutput.model_validate(raw)
    except ValidationError as err:
        raise ValueError(
            f"Research output failed validation: {str(err)[:300]}"
        ) from err
    return out.model_copy(
        update={"probability_yes": min(0.99, max(0.01, out.probability_yes))}
    )
