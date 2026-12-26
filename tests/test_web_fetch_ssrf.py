"""web_fetch (the agent tool for non-Anthropic providers) fetches URLs a model
chose, possibly on a prompt injection's say-so. It must not reach the machine
itself, its private network or a cloud metadata endpoint, directly or through a
redirect, and must not read an unbounded body."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

import httpx
import pytest

from pmbot.research import web_search
from pmbot.research.web_search import BlockedUrlError, fetch_page_text

PUBLIC = "93.184.215.14"


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    table: dict[str, list[str]] = {"example.com": [PUBLIC], "news.example": [PUBLIC]}

    def getaddrinfo(host: str, port: Any, *a: Any, **k: Any) -> list[Any]:
        try:  # an IP literal resolves to itself, as with the real getaddrinfo
            ipaddress.ip_address(host)
            table.setdefault(host, [host])
        except ValueError:
            pass
        if host not in table:
            raise socket.gaierror("unknown host")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
            for ip in table[host]
        ]

    monkeypatch.setattr(web_search.socket, "getaddrinfo", getaddrinfo)
    return table


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> dict[str, httpx.Response]:
    routes: dict[str, httpx.Response] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url)
        if key not in routes:
            return httpx.Response(404)
        return routes[key]

    monkeypatch.setattr(
        web_search,
        "_client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return routes


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://localhost:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://[::1]/",
        "http://[fd00::1]/",
        "http://0.0.0.0/",
        "http://224.0.0.1/",
        "file:///etc/passwd",
        "ftp://example.com/",
        "http://user:pw@example.com/",
    ],
)
def test_private_and_odd_targets_are_refused(dns: Any, server: Any, url: str) -> None:
    dns["localhost"] = ["127.0.0.1"]
    with pytest.raises(BlockedUrlError) as e:
        fetch_page_text(url)
    assert "Cannot resolve" not in str(e.value)  # refused for what it is, not for DNS


def test_a_public_name_that_resolves_to_a_private_address_is_refused(
    dns: Any, server: Any
) -> None:
    dns["internal.example"] = ["10.1.2.3"]
    with pytest.raises(BlockedUrlError, match="10.1.2.3"):
        fetch_page_text("https://internal.example/")


def test_any_private_address_among_several_is_refused(dns: Any, server: Any) -> None:
    dns["mixed.example"] = [PUBLIC, "127.0.0.1"]
    with pytest.raises(BlockedUrlError):
        fetch_page_text("https://mixed.example/")


def test_a_public_page_is_fetched_as_text(dns: Any, server: Any) -> None:
    server["https://example.com/a"] = httpx.Response(
        200, text="<p>Hello <b>world</b></p><script>x()</script>"
    )
    assert fetch_page_text("https://example.com/a") == "Hello world"


def test_redirects_are_checked_at_every_hop(dns: Any, server: Any) -> None:
    server["https://example.com/r"] = httpx.Response(
        302, headers={"Location": "https://news.example/b"}
    )
    server["https://news.example/b"] = httpx.Response(200, text="ok")
    assert fetch_page_text("https://example.com/r") == "ok"
    server["https://example.com/evil"] = httpx.Response(
        302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
    )
    with pytest.raises(BlockedUrlError):
        fetch_page_text("https://example.com/evil")


def test_too_many_redirects(dns: Any, server: Any) -> None:
    server["https://example.com/loop"] = httpx.Response(
        302, headers={"Location": "/loop"}
    )
    with pytest.raises(BlockedUrlError, match="redirects"):
        fetch_page_text("https://example.com/loop")


def test_the_body_read_is_bounded(dns: Any, server: Any) -> None:
    server["https://example.com/big"] = httpx.Response(
        200, text="a" * (web_search.MAX_BODY_BYTES * 2)
    )
    out = fetch_page_text("https://example.com/big", max_chars=10**9)
    assert len(out) <= web_search.MAX_BODY_BYTES
