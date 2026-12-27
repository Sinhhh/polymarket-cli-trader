"""Waiting out a short network failure, for reads only. An order is never sent
again here: one that got no answer may have been taken."""

from __future__ import annotations

from collections.abc import Callable
from time import sleep
from typing import TypeVar

import httpx

T = TypeVar("T")

# Seconds before each new try. Measured on 2026-12-27: both Polymarket hosts
# failed for about the first 10 seconds of three cycles, then answered.
WAITS = (5.0, 15.0)
TRIES = len(WAITS) + 1


class NetworkError(RuntimeError):
    """No answer came: the connection failed, was cut or took too long."""


# OSError covers a reset, a refused connection, no route and TimeoutError.
NO_ANSWER = (NetworkError, OSError, httpx.TransportError)


def read_patiently(read: Callable[[], T]) -> tuple[T, int]:
    """read's result and how many tries before it failed. Only a missing answer
    is asked for again; the last failure is raised as it is."""
    for i, wait in enumerate(WAITS):
        try:
            return read(), i
        except NO_ANSWER:
            sleep(wait)
    return read(), len(WAITS)
