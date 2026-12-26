"""Unattended operation (roadmap v0.12): alerts, the clock check and daily backups.
Nothing here decides a trade, and nothing here may fail a cycle."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any


def bounded(fn: Callable[[], Any], seconds: float) -> Any:
    """fn's result, or TimeoutError after `seconds` whatever it is waiting for. An
    HTTP client's own timeout covers neither DNS nor an answer that trickles in.
    The abandoned thread is a daemon: it never keeps the process alive."""
    out: list[Any] = []
    err: list[Exception] = []

    def run() -> None:
        try:
            out.append(fn())
        except Exception as e:  # noqa: BLE001 — raised again below
            err.append(e)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if err:
        raise err[0]
    if not out:
        raise TimeoutError(f"no answer in {seconds:g}s")
    return out[0]
