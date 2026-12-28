"""What a research provider must return. The probability is the provider's
independent estimate that the market resolves YES. Providers are deliberately NOT
shown the live market price: an estimate anchored on the price produces a
"mechanical" edge that is just noise around the market (the failure mode the
Kalshi bot has to detect after the fact)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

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


Method = Literal["base_rate", "decomposition", "evidence"]
METHODS: tuple[Method, ...] = ("base_rate", "decomposition", "evidence")


class MethodEstimate(BaseModel):
    method: Method
    probability: float = Field(ge=0, le=1)
    note: str  # prior / reference class, evidence used, why adjusted, limits


# ResearchOutput fields pmbot sets itself, never the provider: not in the JSON
# schema the model is given, and dropped from its answer by the parser.
PMBOT_SET_FIELDS = frozenset(
    {
        "normalization_notes",
        "evidence_mode",
        "web_results",
        "unverified_sources",
        "evidence_grade_reported",
        "research_mode",
        "roles",
        "usage",
        "prompt_hash",
        "evidence",
        "raw_answer",
        "served_model",
        "search_cuts",
        "asked_on",
    }
)


class EvidenceItem(BaseModel):
    """One web search result a model was given (roadmap v0.11.1 §8.3). What the
    provider does not return stays None: Claude's hosted search returns the page
    encrypted, so its `text` is only what the answer quoted."""

    url: str
    title: str | None = None
    query: str | None = None
    published_at: str | None = None
    retrieved_at: int | None = None
    text: str | None = None


# --- Multi-role research (roadmap v0.9). Only the researcher (ResearchOutput)
# carries a probability: neither role model below has one, and extra keys in a
# model's answer are dropped (extra="ignore"), so one cannot come out of them.

ResolutionKind = Literal[
    "ambiguous_wording",
    "unverified_condition",
    "oracle_or_dispute_risk",
    "question_mismatch",
]
RESOLUTION_KINDS: tuple[ResolutionKind, ...] = (
    "ambiguous_wording",
    "unverified_condition",
    "oracle_or_dispute_risk",
    "question_mismatch",
)
Severity = Literal["low", "medium", "high"]
SEVERITIES: tuple[Severity, ...] = ("low", "medium", "high")
CounterKind = Literal[
    "counter_evidence",
    "weak_assumption",
    "failure_condition",
    "unresolved_counterargument",
]
COUNTER_KINDS: tuple[CounterKind, ...] = (
    "counter_evidence",
    "weak_assumption",
    "failure_condition",
    "unresolved_counterargument",
)
Strength = Literal["weak", "moderate", "strong"]
STRENGTHS: tuple[Strength, ...] = ("weak", "moderate", "strong")


class ResolutionFlag(BaseModel):
    model_config = ConfigDict(extra="ignore")
    kind: ResolutionKind
    severity: Severity
    detail: str
    quote: str  # the passage of the rules it refers to


class ResolutionReview(BaseModel):
    """Resolution analyst: risk flags only."""

    model_config = ConfigDict(extra="ignore")
    flags: list[ResolutionFlag] = Field(default_factory=list)
    summary: str = ""


class CounterItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    kind: CounterKind
    strength: Strength
    detail: str
    source_url: str | None = None
    # Set by pmbot, never by the model (None without a source_url):
    # url_in_results — source_url was among the reviewer's own search results;
    # source_origin — where it was found: the reviewer's search, a source the
    # forecaster cited that its own search returned, or no search at all.
    # (called source_verified before 0.11.3; it never meant the claim is true).
    url_in_results: bool | None = Field(
        default=None, validation_alias=AliasChoices("url_in_results", "source_verified")
    )
    source_origin: (
        Literal["reviewer_search", "forecaster_source", "not_found"] | None
    ) = None


class AdversarialReview(BaseModel):
    """Adversarial reviewer: counter-evidence only."""

    model_config = ConfigDict(extra="ignore")
    items: list[CounterItem] = Field(default_factory=list)
    summary: str = ""


class RoleRun(BaseModel):
    role: Literal["researcher", "resolution", "adversarial"]
    ok: bool
    error: str | None = None
    prompt_hash: str
    usage: dict[str, int | None] = Field(default_factory=dict)
    # "worst_case" when the role failed: what it used is unknown, so the
    # budget is charged the most it could have used.
    charged: Literal["measured", "worst_case"] = "measured"
    served_model: str | None = None  # the model that answered (extra roles only)
    # Never in the record: an answer as it came may hold a probability a role is
    # not allowed to give. Kept in the report's raw_answer column alone.
    raw_answer: str | None = Field(default=None, exclude=True)
    evidence: list[EvidenceItem] = Field(default_factory=list, exclude=True)


class PolicyEffectApplied(BaseModel):
    role: Literal["resolution", "adversarial"]
    kind: str
    level: str  # severity or strength
    effect: str  # role_policy.Effect
    widen_pp: float = 0.0
    mapped: bool  # False: not in the policy table, so display_only


class RolesRecord(BaseModel):
    """What the two extra roles returned and what the policy made of it."""

    complete: bool  # every role ran and parsed
    resolution: ResolutionReview | None = None
    adversarial: AdversarialReview | None = None
    runs: list[RoleRun] = Field(default_factory=list)
    policy_hash: str
    effects: list[PolicyEffectApplied] = Field(default_factory=list)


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
    # Structured forecasting (absent from reports made before it existed).
    # The range is a plausible range, not a calibrated confidence interval.
    probability_low: float | None = Field(default=None, ge=0, le=1)
    probability_high: float | None = Field(default=None, ge=0, le=1)
    method_estimates: list[MethodEstimate] = Field(default_factory=list)
    invalidation: list[str] = Field(default_factory=list)
    # Set by the parser, never by the provider: what it had to fix in the answer.
    normalization_notes: list[str] = Field(default_factory=list)
    # Set by research/evidence.check_evidence, never by the model (None on
    # reports made before it): whether web results existed, how many, cited
    # sources not among them, and the grade the model gave before any cap.
    evidence_mode: Literal["web", "none"] | None = None
    web_results: int | None = None
    unverified_sources: list[str] = Field(default_factory=list)
    evidence_grade_reported: Literal["A", "B", "C", "D"] | None = None
    # Set by pmbot (research/roles.run_research): the research.mode that made the
    # report (None before v0.9: single), the roles record in "roles" mode, and
    # what the run used.
    research_mode: Literal["single", "roles"] | None = None
    roles: RolesRecord | None = None
    usage: dict[str, int | None] | None = None
    # The researcher's prompt hash when the report was made (None before v0.9.1).
    prompt_hash: str | None = None
    # What was left out of the researcher's search results for stating a crowd
    # price ({"sentences", "pages", "sites"}, see web_search.gather); None without a search of pmbot's own.
    search_cuts: dict[str, int] | None = None
    asked_on: str | None = None  # the date the prompt gave as today
    # Stored in columns and rows of their own, so never part of the dump: the
    # search results, the answer as it came, and the model that answered (a
    # server-side fallback can differ from the one asked).
    evidence: list[EvidenceItem] = Field(default_factory=list, exclude=True)
    raw_answer: str | None = Field(default=None, exclude=True)
    served_model: str | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _check_structure(self) -> ResearchOutput:
        if (self.probability_low is None) != (self.probability_high is None):
            raise ValueError(
                "probability_low and probability_high must both be set or both be null"
            )
        if (
            self.probability_low is not None
            and self.probability_high is not None
            and not (
                self.probability_low <= self.probability_yes <= self.probability_high
            )
        ):
            raise ValueError("probability range must contain probability_yes")
        seen = [m.method for m in self.method_estimates]
        if len(seen) != len(set(seen)):
            raise ValueError("each method may appear only once in method_estimates")
        return self


def range_width(r: ResearchOutput) -> float | None:
    if r.probability_low is None or r.probability_high is None:
        return None
    return r.probability_high - r.probability_low


@dataclass
class MethodStatus:
    complete: bool  # all three methods present
    spread: float | None  # max − min; None unless complete
    missing: list[Method]


def method_status(r: ResearchOutput) -> MethodStatus:
    """Spread across methods. Missing methods are reported, never read as agreement."""
    present = {m.method for m in r.method_estimates}
    missing = [m for m in METHODS if m not in present]
    if missing:
        return MethodStatus(False, None, missing)
    probs = [m.probability for m in r.method_estimates]
    return MethodStatus(True, max(probs) - min(probs), [])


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
        "probability_low",
        "probability_high",
        "method_estimates",
        "invalidation",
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
        "probability_low": {
            "type": ["number", "null"],
            "description": "Low end (0 to 1) of the plausible range for probability_yes; not a statistical confidence interval",
        },
        "probability_high": {
            "type": ["number", "null"],
            "description": "High end (0 to 1) of the plausible range for probability_yes",
        },
        "method_estimates": {
            "type": "array",
            "description": "Exactly one estimate for each of base_rate, decomposition and evidence",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["method", "probability", "note"],
                "properties": {
                    "method": {"type": "string", "enum": list(METHODS)},
                    "probability": {
                        "type": "number",
                        "description": "This method's probability (0 to 1) of YES",
                    },
                    "note": {
                        **_STR,
                        "description": "Prior or reference class, evidence used, why it was adjusted, and its limits",
                    },
                },
            },
        },
        "invalidation": {
            "type": "array",
            "description": "1-3 specific, observable events that would make this estimate wrong",
            "items": _STR,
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
class Usage:
    """What provider calls used. Tokens are None when a provider does not report them."""

    llm_calls: int = 0
    web_searches: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    # Waits for a busy provider (research.busy): how many, and their seconds.
    waits: int = 0
    waited_seconds: int = 0

    def add(self, o: Usage) -> Usage:
        def tok(a: int | None, b: int | None) -> int | None:
            return None if a is None and b is None else (a or 0) + (b or 0)

        return Usage(
            self.llm_calls + o.llm_calls,
            self.web_searches + o.web_searches,
            tok(self.input_tokens, o.input_tokens),
            tok(self.output_tokens, o.output_tokens),
            self.waits + o.waits,
            self.waited_seconds + o.waited_seconds,
        )

    def to_dict(self) -> dict[str, int | None]:
        return {
            "llm_calls": self.llm_calls,
            "web_searches": self.web_searches,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        } | (
            {"waits": self.waits, "waited_seconds": self.waited_seconds}
            if self.waits or self.waited_seconds
            else {}
        )

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> Usage:
        d = d or {}
        return cls(
            int(d.get("llm_calls") or 0),
            int(d.get("web_searches") or 0),
            d.get("input_tokens"),
            d.get("output_tokens"),
            int(d.get("waits") or 0),
            int(d.get("waited_seconds") or 0),
        )


@dataclass
class JsonCall:
    """One structured provider call: the answer text, its web search results
    (empty without search), what it used and which model answered."""

    text: str
    evidence: list[EvidenceItem]
    usage: Usage
    served_model: str | None = None
    search_cuts: dict[str, int] | None = None  # web_search.gather

    @property
    def result_urls(self) -> list[str]:
        return [e.url for e in self.evidence]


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
    # Market and event slug: not for prompts, only to recognise copies of the
    # market's own page among search results.
    slugs: tuple[str, ...] = ()


class ResearchProvider(Protocol):
    name: str
    model: str

    def research(self, subject: ResearchSubject) -> ResearchOutput: ...
