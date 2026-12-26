"""The order-book builder the SDK stream needs (contender B).

A sequence advances by one per level update. A skipped number, another epoch or
a missing sequence means updates were lost: the book is invalid until the next
snapshot."""

from __future__ import annotations

Seq = tuple[str, int] | None


class Book:
    def __init__(self) -> None:
        self._bids: dict[float, float] = {}
        self._asks: dict[float, float] = {}
        self._cursor: Seq = None
        self._ts = 0
        self.valid = False
        self.reason = "no snapshot"

    def invalidate(self, reason: str) -> None:
        self.valid, self.reason, self._cursor = False, reason, None

    def snapshot(
        self, bids: list[list[float]], asks: list[list[float]], seq: Seq, ts: int
    ) -> None:
        if self.valid and self._cursor and seq and seq[0] == self._cursor[0]:
            if seq[1] < self._cursor[1]:
                return
        elif self.valid and seq is None and ts < self._ts:
            return
        self._bids = {p: s for p, s in bids if s > 0}
        self._asks = {p: s for p, s in asks if s > 0}
        self._cursor, self._ts, self.valid = seq, ts, True

    def change(self, side: str, price: float, size: float, seq: Seq, ts: int) -> bool:
        """Apply one level update; whether the book took it."""
        if not self.valid:
            return False
        if self._cursor is None:
            # An unsequenced snapshot may already hold this update.
            if ts < self._ts:
                return False
        elif seq is None:
            self.invalidate("sequence missing")
            return False
        elif seq[0] != self._cursor[0]:
            self.invalidate("new epoch")
            return False
        elif seq[1] <= self._cursor[1]:
            return False
        elif seq[1] != self._cursor[1] + 1:
            self.invalidate(f"skipped {seq[1] - self._cursor[1] - 1}")
            return False
        levels = self._bids if side == "BUY" else self._asks
        if size > 0:
            levels[price] = size
        else:
            levels.pop(price, None)
        self._cursor, self._ts = seq or self._cursor, max(ts, self._ts)
        return True

    def bids(self) -> list[list[float]]:
        return [[p, self._bids[p]] for p in sorted(self._bids, reverse=True)]

    def asks(self) -> list[list[float]]:
        return [[p, self._asks[p]] for p in sorted(self._asks)]
