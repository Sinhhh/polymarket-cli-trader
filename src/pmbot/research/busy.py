"""A busy LLM provider: wait, send the request again, and know when to stop
(roadmap v0.11.7 part A).

A 429 that is a limit per minute or an overloaded provider, a 503, and
Anthropic's 529 pass by themselves, but not within the second or two the SDKs
retry for. So research clients have the SDK's retries off and send through
`Patience.call`. Only the LLM request is repeated: its searches already ran.

One Patience is shared by all research of one scan, or of one runtime cycle: a
wait told to one worker holds all of them, and once a run has waited for nothing
no further run is started. The numbers are constants, not settings: a new guarded
setting would end the running epoch. A quota used up for the day is an account
error (research.account), and is never waited for."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from typing import TypeVar

import anthropic
import openai

from .account import account_problem
from .types import Usage

WAITS = (15.0, 30.0, 60.0)  # seconds before the 2nd, 3rd and 4th request
MAX_RETRY_AFTER = 120.0  # a provider asking for longer ends the run
CYCLE_WAIT = 300.0  # all waits of one scan or cycle together
QUICK_RETRIES = 2  # connection errors and other 5xx, as the SDKs do
BUSY = "provider busy"  # why a market was not researched
BUSY_STATUS = (429, 503, 529)

T = TypeVar("T")


class ProviderBusy(RuntimeError):
    """The provider stayed busy through every wait. `started` is False for a run
    that sent nothing because an earlier one had already found that out."""

    def __init__(
        self, reason: str, *, started: bool = True, waits: int = 0, waited: float = 0
    ) -> None:
        super().__init__(reason)
        self.started, self.waits, self.waited = started, waits, round(waited)


def _status(err: BaseException) -> int | None:
    if isinstance(err, anthropic.APIStatusError | openai.APIStatusError):
        # An error inside a stream that had begun has status 200: work was done,
        # so it is not sent again.
        return int(err.status_code)
    return None


def _header(err: BaseException, name: str) -> str | None:
    if isinstance(err, anthropic.APIStatusError | openai.APIStatusError):
        value = err.response.headers.get(name)
        return str(value) if value is not None else None
    return None


def retry_after(err: BaseException) -> float | None:
    """The seconds the provider asked to wait, or None without a usable answer."""
    ms, text = _header(err, "retry-after-ms"), _header(err, "retry-after")
    seconds = math.nan
    try:
        if ms is not None:
            seconds = float(ms) / 1000
        elif text is not None:
            seconds = float(text)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(text or "").timestamp() - time.time()
        except (ValueError, OverflowError):
            return None
    return seconds if seconds > 0 else None  # nan > 0 is False


def _passing(err: BaseException) -> bool:
    """A connection or server error worth another try at once."""
    if isinstance(err, anthropic.APIConnectionError | openai.APIConnectionError):
        return True
    status = _status(err)
    return status is not None and (status in (408, 409) or status >= 500)


class Patience:
    def __init__(
        self,
        *,
        waits: tuple[float, ...] = WAITS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.waits, self._clock, self._sleep = waits, clock, sleep
        self._lock = threading.Lock()
        self._until = -math.inf  # nobody sends before this
        self.spent = 0.0
        self.gave_up = False

    def check(self) -> None:
        """Refuse a run before its searches when the provider is known busy."""
        if self.gave_up:
            raise ProviderBusy(f"{BUSY}: not started", started=False)

    def _extend(self, seconds: float) -> bool:
        """Hold everyone for `seconds` from now; False when the limit on all
        waits forbids it. Overlapping waits count once."""
        with self._lock:
            now = self._clock()
            added = max(0.0, now + seconds - max(self._until, now))
            if self.spent + added > CYCLE_WAIT + 1e-6:
                return False
            self.spent += added
            self._until = max(self._until, now + seconds)
            return True

    def _hold(self) -> float:
        """Sleep until nobody has to wait; the seconds that took."""
        t0 = self._clock()
        while True:
            with self._lock:
                left = self._until - self._clock()
            if left <= 0:
                return self._clock() - t0
            self._sleep(left)

    def call(self, send: Callable[[], T]) -> tuple[T, Usage]:
        """`send()`'s result, and how often and how long it waited (nothing else
        of the Usage is set). Raises ProviderBusy when waiting did not help."""
        waits, quick, waited = 0, 0, 0.0
        while True:
            waited += self._hold()
            try:
                return send(), Usage(waits=waits, waited_seconds=round(waited))
            except Exception as err:
                if account_problem(err):
                    raise
                final = _header(err, "x-should-retry") == "false"
                if _status(err) in BUSY_STATUS:
                    asked = retry_after(err)
                    if (
                        final
                        or waits >= len(self.waits)
                        or (asked is not None and asked > MAX_RETRY_AFTER)
                        or not self._extend(asked or self.waits[waits])
                    ):
                        self.gave_up = True
                        raise ProviderBusy(
                            str(err), waits=waits, waited=waited
                        ) from err
                    waits += 1
                elif _passing(err) and not final and quick < QUICK_RETRIES:
                    self._sleep(0.5 * 2**quick)
                    quick += 1
                else:
                    raise
