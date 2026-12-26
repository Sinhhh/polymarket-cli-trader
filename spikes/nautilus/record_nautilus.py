"""Process A: a Nautilus node with one data client and nothing else.

python record_nautilus.py DIR"""

from __future__ import annotations

import common

common.check_environment(needs_home=False)

import os  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from nautilus_trader.adapters.polymarket import (  # noqa: E402
    PolymarketDataClientConfig,
    PolymarketDataClientFactory,
    PolymarketInstrumentProviderConfig,
)
from nautilus_trader.common import (  # noqa: E402
    DataActor,
    DataActorConfig,
    Environment,
)
from nautilus_trader.live import LiveNode  # noqa: E402
from nautilus_trader.model import BookType, InstrumentId, TraderId  # noqa: E402

common.check_environment(needs_home=False)


def instrument_ids(markets: list[dict[str, Any]]) -> list[InstrumentId]:
    return [
        InstrumentId.from_str(f"{m['condition_id']}-{a}.POLYMARKET")
        for m in markets
        for a in m["asset_ids"]
    ]


def asset(instrument_id: Any) -> str:
    return str(instrument_id).rsplit(".", 1)[0].rsplit("-", 1)[1]


def data_config(ids: list[InstrumentId]) -> PolymarketDataClientConfig:
    return PolymarketDataClientConfig(
        instrument_config=PolymarketInstrumentProviderConfig(load_ids=ids),
        proxy_url=os.environ.get("HTTPS_PROXY"),
        subscribe_new_markets=False,
        resolve_poll_max_wait_secs=24 * 3600,
        update_instruments_interval_mins=15,
    )


class RecorderConfig(DataActorConfig):
    """The base class takes no arguments of ours, so they travel in here."""

    def __init__(self, *, folder: Path, ids: list[InstrumentId], **_: Any) -> None:
        super().__init__()
        self.folder, self.ids = folder, ids


class Recorder(DataActor):
    def __init__(self, config: RecorderConfig) -> None:
        super().__init__(config)
        self.w = common.Writer(config.folder, "nautilus")
        self.ids = config.ids
        self.last: dict[str, Any] = {}
        self.w.write("gap", reason="start")

    def on_start(self) -> None:
        self.subscribe_socket_state()
        for i in self.ids:
            self.subscribe_book_deltas(i, BookType.L2_MBP, managed=True)
            self.subscribe_instrument_close(i)
        self.w.heartbeat()
        self.clock.set_timer_ns(
            "beat",
            common.HEARTBEAT_S * 1_000_000_000,
            callback=lambda _e: self.w.heartbeat(),
        )

    def on_socket_state(self, event: Any) -> None:
        state = str(event.state).rsplit(".", 1)[-1]
        self.w.write("connection", state=state)
        if state != "CONNECTED":
            self.last.clear()
            self.w.write("gap", reason=f"socket {state}")

    def on_book_deltas(self, deltas: Any) -> None:
        a = asset(deltas.instrument_id)
        b = self.cache.order_book(deltas.instrument_id)
        if b is None:
            return
        top = tuple(
            common.trim([float(x.price), float(x.size())] for x in side(50))
            for side in (b.bids, b.asks)
        )
        if self.last.get(a) != top:
            self.last[a] = top
            self.w.write(
                "book",
                a,
                ts_event_ms=deltas.ts_event // 1_000_000,
                bids=top[0],
                asks=top[1],
            )

    def on_instrument_close(self, close: Any) -> None:
        self.w.write(
            "close", asset(close.instrument_id), payout=float(close.close_price)
        )


def main(folder: Path) -> None:
    ids = instrument_ids(common.load_markets(folder / "markets.json"))
    node = (
        LiveNode.builder("SPIKE", TraderId.from_str("SPIKE-001"), Environment.LIVE)
        .add_data_client(None, PolymarketDataClientFactory(), data_config(ids))
        .build()
    )
    node.add_actor(Recorder(RecorderConfig(folder=folder, ids=ids)))
    node.run()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
