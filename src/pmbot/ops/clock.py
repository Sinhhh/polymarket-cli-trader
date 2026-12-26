"""The local clock against the exchange's (roadmap v0.12 §4.3)."""

from __future__ import annotations

import time

import httpx

from . import bounded

TIME_URL = "https://clob.polymarket.com/time"
TIMEOUT = 5.0
MAX_SKEW = 30.0  # seconds; past it nothing new is opened


def exchange_time() -> float:
    """The exchange answers in whole seconds: on average half a second ago."""
    res = httpx.get(TIME_URL, timeout=TIMEOUT)
    res.raise_for_status()
    return int(res.text) + 0.5


def skew() -> float:
    """Seconds the exchange is ahead of this machine. It read its clock somewhere
    within the round trip: halfway is taken, so the error is at most half of it."""
    t0 = time.time()
    theirs: float = bounded(exchange_time, TIMEOUT)
    return theirs - (t0 + time.time()) / 2
