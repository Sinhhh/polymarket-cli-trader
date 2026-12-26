"""Process B: the official SDK's public stream.   python record_sdk.py DIR"""

from __future__ import annotations

import common

common.check_environment(needs_home=True)

import asyncio  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from book import Book, Seq  # noqa: E402
from polymarket import AsyncPublicClient  # noqa: E402
from polymarket.streams import MarketSpec  # noqa: E402

common.check_environment(needs_home=True)


def _seq(x: Any) -> Seq:
    return (x.sequence.epoch, x.sequence.value) if x.sequence else None


def _ms(ts: Any) -> int:
    return int(ts.timestamp() * 1000) if ts else 0


def _levels(levels: Any) -> list[list[float]]:
    return [[float(x.price), float(x.size)] for x in levels]


class Recorder:
    def __init__(self, folder: Path) -> None:
        self.markets = common.load_markets(folder / "markets.json")
        self.w = common.Writer(folder, "sdk")
        self.books = {a: Book() for m in self.markets for a in m["asset_ids"]}
        self.last: dict[str, Any] = {}
        self.w.write("gap", reason="start")

    def invalid(self, asset: str | None, reason: str) -> None:
        for a in [asset] if asset else list(self.books):
            self.last.pop(a, None)
            self.books[a].invalidate(reason)
        self.w.write("gap", asset, reason=reason)

    def record(self, asset: str, ts: int) -> None:
        b = self.books[asset]
        top = (common.trim(b.bids()), common.trim(b.asks()))
        if self.last.get(asset) != top:
            self.last[asset] = top
            self.w.write("book", asset, ts_event_ms=ts, bids=top[0], asks=top[1])

    def handle(self, e: Any) -> bool:
        """One event; True when the market needs a fresh subscription."""
        p, ts = e.payload, _ms(getattr(e.payload, "timestamp", None))
        if e.type == "book" and p.asset_id in self.books:
            self.books[p.asset_id].snapshot(
                _levels(p.bids), _levels(p.asks), _seq(p), ts
            )
            self.record(p.asset_id, ts)
        elif e.type == "price_change":
            touched = set()
            for c in p.price_changes:
                b = self.books.get(c.asset_id)
                if b is None or not b.valid:
                    continue
                b.change(c.side, float(c.price), float(c.size), _seq(c), ts)
                if not b.valid:
                    self.invalid(c.asset_id, b.reason)
                    return True
                touched.add(c.asset_id)
            for a in touched:
                self.record(a, ts)
        elif e.type == "market_resolved" and p.winning_asset_id:
            for a in p.asset_ids or ():
                if a in self.books:
                    won = a == p.winning_asset_id
                    self.w.write("close", a, payout=1.0 if won else 0.0)
        return False

    async def follow(self, client: AsyncPublicClient, assets: list[str]) -> None:
        while True:
            h = await client.subscribe(
                MarketSpec(asset_ids=assets, custom_feature_enabled=True)
            )
            lost = 0
            async for e in h:
                if h.dropped > lost:
                    lost = h.dropped
                    for a in assets:
                        self.invalid(a, "queue dropped events")
                    break
                if self.handle(e):
                    break
            await h.close()
            await asyncio.sleep(1)

    async def watch(self, client: AsyncPublicClient) -> None:
        """The SDK tells nobody that its socket closed, so this reads a private
        attribute. Counted as a workaround in the report."""
        was = False
        while True:
            m = client._market_manager
            is_open = bool(m and m.is_open)
            if was and not is_open:
                self.invalid(None, "socket closed")
            if is_open != was:
                self.w.write("connection", state="open" if is_open else "closed")
            was = is_open
            await asyncio.sleep(0.25)

    async def beat(self) -> None:
        while True:
            self.w.heartbeat()
            await asyncio.sleep(common.HEARTBEAT_S)

    async def main(self) -> None:
        async with AsyncPublicClient() as client, asyncio.TaskGroup() as g:
            g.create_task(self.beat())
            g.create_task(self.watch(client))
            for m in self.markets:
                g.create_task(self.follow(client, m["asset_ids"]))


if __name__ == "__main__":
    asyncio.run(Recorder(Path(sys.argv[1])).main())
