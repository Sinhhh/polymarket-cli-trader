"""Tavily search and a minimal page fetch, for non-Anthropic providers (which lack
a server-side search tool) and for Claude with research.search = tavily."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from dataclasses import dataclass

import httpx

from ..db import now_sec
from ..utils.bot_config import str_setting
from .account import ResearchBlocked
from .types import EvidenceItem, ResearchSubject

RESULTS_PER_QUERY = 5
MAX_RESULTS = 10
RESEARCH_QUERIES = 2
# Tavily's answers that no later search will get past: a bad key, no access, the
# plan's or key's limit reached, the pay-as-you-go limit reached.
_REFUSED = {
    401: "key rejected",
    403: "no access",
    432: "credit limit reached",
    433: "pay-as-you-go limit reached",
}


@dataclass
class WebResult:
    title: str
    url: str
    content: str
    published_date: str | None = None
    query: str | None = None
    retrieved_at: int | None = None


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
            "search_depth": str_setting("research.tavily_depth"),
            "topic": "news",
            "days": 30,
        },
        timeout=30,
    )
    if why := _REFUSED.get(res.status_code):
        raise ResearchBlocked(f"Tavily: {why} ({res.status_code})")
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


def research_queries(subject: ResearchSubject) -> list[str]:
    return [subject.question, f"{subject.event_title or subject.question} latest news"]


def gather(queries: list[str]) -> tuple[list[WebResult], int]:
    """Tavily results for the queries (deduplicated), and how many queries ran.
    One failed query is left out. When all fail there is no evidence to forecast
    on, so the run fails; a refused account stops research (ResearchBlocked)."""
    found: list[WebResult] = []
    seen: set[str] = set()
    failed: list[Exception] = []
    for q in queries:
        try:
            batch = tavily_search(q, RESULTS_PER_QUERY)
        except ResearchBlocked:
            raise
        except Exception as e:  # noqa: BLE001 — another query may still work
            failed.append(e)
            continue
        for r in batch:
            if r.url not in seen:
                seen.add(r.url)
                r.query, r.retrieved_at = q, now_sec()
                found.append(r)
    if queries and len(failed) == len(queries):
        last = failed[-1]
        raise RuntimeError(
            f"Web search failed: {type(last).__name__}: {last}"
        ) from last
    return found[:MAX_RESULTS], len(queries)


def as_evidence(results: list[WebResult]) -> list[EvidenceItem]:
    return [
        EvidenceItem(
            url=r.url,
            title=r.title,
            query=r.query,
            published_at=r.published_date,
            retrieved_at=r.retrieved_at,
            text=r.content or None,
        )
        for r in results
    ]


MAX_REDIRECTS = 5
MAX_BODY_BYTES = 2_000_000


class BlockedUrlError(ValueError):
    """A URL web_fetch will not fetch (a private address, a bad scheme, …)."""


def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": "polymarket-bot-cli/0.2"}, timeout=20)


def _check_url(url: httpx.URL) -> None:
    """Refuse anything but http(s) to a host whose every address is public.
    Every address the name resolves to is checked, so a public-looking name
    that points at the machine, its network or a metadata service is refused.

    Residual risk: the HTTP client resolves the name again when it connects, so
    a name that changes its answer between the two lookups (DNS rebinding) is
    not stopped here. Run the agent behind an egress proxy or firewall where
    that matters."""
    if url.scheme not in ("http", "https"):
        raise BlockedUrlError(
            f"Only http(s) URLs can be fetched, not {url.scheme or 'none'}:"
        )
    if url.userinfo:
        raise BlockedUrlError("URLs with credentials are not fetched")
    host = url.host
    if not host:
        raise BlockedUrlError("The URL has no host")
    try:
        infos = socket.getaddrinfo(
            host,
            url.port or (443 if url.scheme == "https" else 80),
            proto=socket.IPPROTO_TCP,
        )
    except (socket.gaierror, UnicodeError) as e:
        raise BlockedUrlError(f"Cannot resolve {host}: {e}") from e
    addrs = {str(info[4][0]) for info in infos}
    if not addrs:
        raise BlockedUrlError(f"Cannot resolve {host}")
    for a in sorted(addrs):
        ip = ipaddress.ip_address(a.split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise BlockedUrlError(
                f"{host} resolves to a non-public address ({a}): not fetched"
            )


def fetch_page_text(url: str, max_chars: int = 12_000) -> str:
    """Readable-text fetch for the agent's web_fetch tool (non-Anthropic
    providers). The URL comes from a model, so every hop is checked: public
    http(s) hosts only, redirects followed by hand (each one checked), at most
    MAX_BODY_BYTES read."""
    try:
        target = httpx.URL(url)
    except (httpx.InvalidURL, TypeError) as e:
        raise BlockedUrlError(f"Not a URL: {e}") from e
    with _client() as client:
        for _ in range(MAX_REDIRECTS + 1):
            _check_url(target)
            with client.stream("GET", target, follow_redirects=False) as res:
                if res.is_redirect and "location" in res.headers:
                    target = target.join(res.headers["location"])
                    continue
                res.raise_for_status()
                body = bytearray()
                for chunk in res.iter_bytes():
                    body += chunk
                    if len(body) >= MAX_BODY_BYTES:
                        del body[MAX_BODY_BYTES:]
                        break
                raw = body.decode(res.encoding or "utf-8", errors="replace")
                break
        else:
            raise BlockedUrlError(f"More than {MAX_REDIRECTS} redirects: not followed")
    text = re.sub(
        r"<script[\s\S]*?</script>|<style[\s\S]*?</style>",
        " ",
        raw,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"<[^>]+>", " ", text).replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", text).strip()[:max_chars]
