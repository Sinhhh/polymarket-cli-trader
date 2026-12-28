"""What a research answer's evidence actually was, checked in Python (review
3.8). The model grades its own evidence; this records whether it had web
results at all, which cited sources were among them, and caps a grade the
record does not support. "In results" means the URL was among the search
results, not that the claim is true or that the page says so. A capped grade lowers the Kelly multiplier
(risk/kelly.kelly_multiplier_for treats C and D as uncertain)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .parse import parse_research_json
from .types import JsonCall, ResearchOutput

CAP = "C"
MAX_SNIPPET = 2000  # characters kept of a result's text


def normalize_url(url: str) -> str:
    """For matching a cited URL to a search result: lower-case scheme and host,
    no www., no fragment, no trailing slash, no utm_* parameters."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    host = (p.hostname or "").lower().removeprefix("www.")
    query = urlencode(
        [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith("utm_")]
    )
    path = p.path.rstrip("/")
    return urlunsplit(("", host, path, query, "")).lstrip("/")


def check_evidence(out: ResearchOutput, result_urls: Iterable[str]) -> ResearchOutput:
    """Record the evidence the provider really had and cap the grade to C when
    it does not hold: no web results at all, or none of the cited sources was
    among them. `result_urls` are the URLs the search returned for this run."""
    found = {normalize_url(u) for u in result_urls if u}
    cited = [s.url for s in out.sources]
    unverified = [u for u in cited if normalize_url(u) not in found]
    verified = len(cited) - len(unverified)
    update: dict[str, object] = {
        "evidence_mode": "web" if found else "none",
        "web_results": len(found),
        "unverified_sources": unverified,
        "evidence_grade_reported": out.evidence_grade,
    }
    notes = list(out.normalization_notes)
    if out.evidence_grade in ("A", "B"):
        why = (
            "no web search results were available"
            if not found
            else (
                "none of the cited sources was among the search results"
                if verified == 0
                else None
            )
        )
        if why:
            update["evidence_grade"] = CAP
            notes.append(f"Evidence grade {out.evidence_grade} capped at {CAP}: {why}")
    if unverified and found:
        notes.append(f"{len(unverified)} cited source(s) not among the search results")
    update["normalization_notes"] = notes
    return out.model_copy(update=update)


def research_output(call: JsonCall, today: datetime) -> ResearchOutput:
    """The researcher's parsed answer, its evidence checked, with the search
    results, the answer as it came, the model that gave it and the day it was asked."""
    out = check_evidence(parse_research_json(call.text), call.result_urls)
    return out.model_copy(
        update={
            "usage": call.usage.to_dict(),
            "evidence": call.evidence,
            "raw_answer": call.text,
            "served_model": call.served_model,
            "search_cuts": call.search_cuts,
            "asked_on": today.date().isoformat(),
        }
    )


def raw_answers(out: ResearchOutput) -> str | None:
    """The report's raw_answer column: the answer as it came, or with
    research.mode roles a JSON object of the three answers by role."""
    if out.roles is None:
        return out.raw_answer
    extra = {r.role: r.raw_answer for r in out.roles.runs if r.role != "researcher"}
    return json.dumps({"researcher": out.raw_answer, **extra})


def url_match(out: ResearchOutput) -> dict[str, float | int | None]:
    """How many of the cited sources were among the search results."""
    cited = len(out.sources)
    # None before the check existed, and nothing to say without a citation.
    known = out.evidence_mode is not None
    hit = cited - len(out.unverified_sources) if known else None
    return {
        "cited_sources": cited,
        "url_in_results": hit,
        "url_in_results_share": hit / cited if hit is not None and cited else None,
    }


def store_evidence(db: sqlite3.Connection, report_id: int, out: ResearchOutput) -> None:
    """One research_evidence row per search result, the reviewer's after the
    researcher's, in the order they were returned."""
    cited = {normalize_url(s.url) for s in out.sources}
    review = out.roles.adversarial if out.roles else None
    cited |= {
        normalize_url(i.source_url)
        for i in (review.items if review else [])
        if i.source_url
    }
    found = out.evidence + [
        e for r in (out.roles.runs if out.roles else []) for e in r.evidence
    ]
    db.executemany(
        """INSERT INTO research_evidence (report_id, rank, url, title, query, published_at, retrieved_at, snippet, content_hash, cited)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (
                report_id,
                rank,
                e.url,
                e.title,
                e.query,
                e.published_at,
                e.retrieved_at,
                e.text[:MAX_SNIPPET] if e.text else None,
                hashlib.sha256(e.text.encode()).hexdigest() if e.text else None,
                int(normalize_url(e.url) in cited),
            )
            for rank, e in enumerate(found, 1)
        ],
    )
