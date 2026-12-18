"""What a research provider must return. The probability is the provider's
independent estimate that the market resolves YES. Providers are deliberately NOT
shown the live market price: an estimate anchored on the price produces a
"mechanical" edge that is just noise around the market (the failure mode the
Kalshi bot has to detect after the fact)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

Impact = Literal["high", "moderate", "low"]


class Driver(BaseModel):
    claim: str
    direction: Literal["yes", "no"]
    impact: Impact


class Catalyst(BaseModel):
    date: str  # ISO date or "unknown"
    event: str
    impact: Impact


class Source(BaseModel):
    title: str
    url: str


class ResearchOutput(BaseModel):
    probability_yes: float = Field(ge=0, le=1)
    confidence: Literal["low", "moderate", "high"]
    evidence_grade: Literal["A", "B", "C", "D"]
    base_rate: str
    summary: str
    resolution_notes: str
    drivers: list[Driver]
    catalysts: list[Catalyst]
    sources: list[Source]


# Hand-written JSON Schema for structured outputs. Kept free of numeric min/max
# keywords (not every structured-output implementation accepts them); pydantic
# enforces the bounds after parsing.
_STR: dict[str, Any] = {"type": "string"}
_IMPACT: dict[str, Any] = {"type": "string", "enum": ["high", "moderate", "low"]}
RESEARCH_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "probability_yes",
        "confidence",
        "evidence_grade",
        "base_rate",
        "summary",
        "resolution_notes",
        "drivers",
        "catalysts",
        "sources",
    ],
    "properties": {
        "probability_yes": {
            "type": "number",
            "description": "Probability (0 to 1) that the market resolves YES",
        },
        "confidence": {"type": "string", "enum": ["low", "moderate", "high"]},
        "evidence_grade": {
            "type": "string",
            "enum": ["A", "B", "C", "D"],
            "description": "A = strong recent primary evidence, D = little or no evidence (estimate is mostly a prior)",
        },
        "base_rate": {
            **_STR,
            "description": "Reference class and base rate used as the prior",
        },
        "summary": {**_STR, "description": "3-6 sentence rationale"},
        "resolution_notes": {
            **_STR,
            "description": "How the resolution criteria apply; ambiguities or edge cases",
        },
        "drivers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["claim", "direction", "impact"],
                "properties": {
                    "claim": _STR,
                    "direction": {"type": "string", "enum": ["yes", "no"]},
                    "impact": _IMPACT,
                },
            },
        },
        "catalysts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["date", "event", "impact"],
                "properties": {"date": _STR, "event": _STR, "impact": _IMPACT},
            },
        },
        "sources": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "url"],
                "properties": {"title": _STR, "url": _STR},
            },
        },
    },
}

Confidence = Literal["very_high", "high", "moderate", "low"]


class ResearchReport(ResearchOutput):
    id: int | None
    market_id: str
    provider: str
    model: str
    created_at: int  # epoch seconds
    expires_at: int
    from_cache: bool
    market_prob_at: float | None = None  # market probability when the report was made
    refresh_reason: str | None = None  # why an existing cached report was replaced
    stale_reason: str | None = (
        None  # why a returned cached report should have been refreshed
    )


@dataclass
class ResearchSubject:
    """Everything a provider needs to know about the market — and nothing about its price."""

    market_id: str
    question: str
    description: str | None
    event_title: str | None
    outcome_label: str | None  # group_item_title for multi-outcome events
    end_date: str | None
    resolution_source: str | None
    category: str | None


class ResearchProvider(Protocol):
    name: str
    model: str

    def research(self, subject: ResearchSubject) -> ResearchOutput: ...
