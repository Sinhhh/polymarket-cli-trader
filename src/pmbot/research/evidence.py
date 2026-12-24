"""What a research answer's evidence actually was, checked in Python (review
3.8). The model grades its own evidence; this records whether it had web
results at all, which cited sources were among them, and caps a grade the
record does not support. A capped grade lowers the Kelly multiplier
(risk/kelly.kelly_multiplier_for treats C and D as uncertain)."""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .types import ResearchOutput

CAP = "C"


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
