"""File locks shared by every pmbot process on this machine (roadmap v0.11.1 §4).

`order_lock` puts BUY commits, guarded setting writes, `kill` and `resume` in one
order. `config_lock` keeps two writers of config.json from losing each other's
change. The OS drops a flock when its holder dies, so neither is ever stale.

Order, for every code path: order_lock, then config_lock, then the database. A
lock may be skipped, never taken out of order. Neither can be taken twice by one
holder."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager

from .paths import app_path, ensure_app_home


class LockTimeoutError(Exception):
    """Someone else held the lock for the whole wait."""


@contextmanager
def _file_lock(name: str, wait: float) -> Iterator[None]:
    try:
        import fcntl
    except ImportError as e:  # pragma: no cover — POSIX only
        raise LockTimeoutError(
            "pmbot needs a POSIX system for its locks (on Windows, use WSL)"
        ) from e
    ensure_app_home()
    fd = os.open(app_path(name), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                left = end - time.monotonic()
                if left <= 0:
                    raise LockTimeoutError(
                        f"{name} is held by another pmbot command (waited {wait:g}s)"
                    ) from None
                time.sleep(min(0.01, left))
        yield
    finally:
        os.close(fd)  # releases the lock


def order_lock(wait: float) -> AbstractContextManager[None]:
    return _file_lock("order.lock", wait)


def config_lock(wait: float) -> AbstractContextManager[None]:
    return _file_lock("config.lock", wait)
