from __future__ import annotations

from datetime import UTC, datetime

from ..llm.untrusted import RULE, block
from .types import ResearchSubject
from .web_search import WebResult

RESEARCH_SYSTEM_PROMPT = (
    """You are a forecasting analyst producing calibrated probabilities for prediction-market questions.

Method:
1. Read the resolution criteria closely. The question resolves on the exact wording, not on the spirit of it.
2. Search for the latest primary-source information (official statements, filings, schedules, polls, data releases). Prefer sources dated close to today.
3. Estimate the probability three ways, one method_estimates entry each:
   - base_rate: the narrowest reference class with enough history, and its historical frequency. This is your prior.
   - decomposition: break YES into the conditions that must all hold and combine them. Do not assume the conditions are independent; condition each step on the ones before it.
   - evidence: start from the prior and update on specific, recent evidence. Reason in odds, not by adding percentage points. Only state a likelihood ratio you can justify from the evidence; never invent one, and do not count the same piece of evidence twice across methods.
   In each note, say what prior or reference class you used, which evidence, why you adjusted, and the method's main limitation.
4. Combine the three into probability_yes, treating decomposition as a cross-check on the other two. Weigh evidence by reliability and recency. Name the strongest arguments on both sides.
5. Give a probability between 0.01 and 0.99. Be calibrated: a 70% forecast should come true about 70% of the time. Avoid false precision; round to the nearest 0.01.
6. Give probability_low and probability_high: the plausible range for probability_yes given what you do not know. It is a judgement of uncertainty, not a statistical confidence interval; make it wider when the evidence is thin or the methods disagree.
7. Check yourself for recency bias (would dropping the newest data point move you a lot?), a compelling story standing in for evidence, multiplying too few conditions, and evidence that is merely easy to recall.
8. List in invalidation 1-3 specific, observable events that would make this estimate wrong.

You are not told the current market price, on purpose: produce an independent estimate.
Grade your evidence honestly. If you found little that is specific to this question, use evidence grade C or D and say the estimate is mostly a prior.
Before answering, restate to yourself what a YES resolution means in the exact wording of the question, and check that probability_yes is the probability of THAT outcome (not its opposite). A driver's direction is "yes" when it makes a YES resolution more likely.

"""
    + RULE
    + "\nReturn only the requested JSON object."
)


def research_user_prompt(s: ResearchSubject, today: datetime | None = None) -> str:
    today = today or datetime.now(UTC)
    lines = [f"Market question: {s.question}"]
    if s.event_title and s.event_title != s.question:
        lines.append(f"Event: {s.event_title}")
    if s.outcome_label:
        lines.append(
            f'This market is the "{s.outcome_label}" outcome of a multi-outcome event.'
        )
    if s.category:
        lines.append(f"Category: {s.category}")
    if s.end_date:
        lines.append(f"Scheduled end date: {s.end_date}")
    if s.resolution_source:
        lines.append(f"Resolution source: {s.resolution_source}")
    lines += [
        "",
        "Resolution criteria (from the market description):",
        (s.description or "").strip() or "(none provided — infer from the question)",
    ]
    return "\n\n".join(
        [
            f"Today is {today.date().isoformat()}.",
            "The market, as its creator wrote it:",
            block("market", "\n".join(lines)),
            "Estimate the probability this market resolves YES. List the main price drivers (with direction), "
            "upcoming catalysts with dates, and the sources you relied on.",
        ]
    )


def evidence_block(results: list[WebResult]) -> str:
    """The search results a provider without a search tool of its own is given."""
    if not results:
        return "No web search results are available; rely on your own knowledge and grade evidence accordingly."
    parts = []
    for i, r in enumerate(results, 1):
        date = f" ({r.published_date})" if r.published_date else ""
        parts.append(f"[{i}] {r.title} — {r.url}{date}\n{r.content[:1200]}")
    return "Web search results gathered for you (cite by URL):\n\n" + block(
        "web_search", "\n\n".join(parts)
    )
