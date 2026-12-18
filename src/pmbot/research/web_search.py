"""Tavily search and a minimal page fetch, for non-Anthropic providers (which lack
a server-side search tool)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

import httpx


@dataclass
class WebResult:
    title: str
    url: str
    content: str
    published_date: str | None = None


def tavily_search(query: str, max_results: int = 5) -> list[WebResult]:
    key = os.environ.get("TAVILY_API_KEY")
    if not key:
        raise RuntimeError("TAVILY_API_KEY is not set")
    res = httpx.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "query": query,
            "max_results": max_results,
            "search_depth": "advanced",
            "topic": "news",
            "days": 30,
        },
        timeout=30,
    )
    res.raise_for_status()
    out = []
    for r in res.json().get("results") or []:
        if r.get("url"):
            out.append(
                WebResult(
                    title=r.get("title") or r["url"],
                    url=r["url"],
                    content=r.get("content") or "",
                    published_date=r.get("published_date"),
                )
            )
    return out


def fetch_page_text(url: str, max_chars: int = 12_000) -> str:
    """Readable-text fetch for the agent's web_fetch tool (non-Anthropic providers)."""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise ValueError("Only http(s) URLs can be fetched")
    res = httpx.get(
        url,
        headers={"User-Agent": "polymarket-bot-cli/0.2"},
        timeout=20,
        follow_redirects=True,
    )
    res.raise_for_status()
    text = re.sub(
        r"<script[\s\S]*?</script>|<style[\s\S]*?</style>",
        " ",
        res.text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"<[^>]+>", " ", text).replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", text).strip()[:max_chars]
