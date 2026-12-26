"""Rows 7 and 8 for contender A: 50/50 replay and fees.

    python check_nautilus.py DIR     (venv A)

The fee part fills simulated orders in a backtest engine, because that is the
only way to make the fee model speak. No venue is connected for it. The result
goes to DIR/nautilus_fees.json; check_fees.py (venv B) compares it with pmbot."""

from __future__ import annotations

import common

common.check_environment(needs_home=False)

import json  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from datetime import UTC, datetime, timedelta  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from nautilus_trader.adapters.polymarket import (  # noqa: E402
    PolymarketDataClientConfig,
    PolymarketDataClientFactory,
    PolymarketFeeModel,
    PolymarketInstrumentProviderConfig,
)
from nautilus_trader.backtest import (  # noqa: E402
    BacktestEngine,
    BacktestEngineConfig,
)
from nautilus_trader.common import (  # noqa: E402
    DataActor,
    DataActorConfig,
    Environment,
)
from nautilus_trader.live import LiveNode  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    InstrumentId,
    Money,
    OmsType,
    OrderSide,
    Quantity,
    QuoteTick,
    TraderId,
)
from nautilus_trader.trading import Strategy  # noqa: E402

common.check_environment(needs_home=False)

HERE = Path(__file__).resolve().parent
PRICES = (0.05, 0.37, 0.50, 0.95)
SHARES = 30


class Sink:
    """Where both parts collect what Nautilus told them."""

    instruments: dict[str, Any] = {}
    closes: dict[str, float] = {}
    fees: dict[str, list[tuple[float, float]]] = {}


class Config(DataActorConfig):
    def __init__(self, *, ids: list[InstrumentId], **_: Any) -> None:
        super().__init__()
        self.ids = ids


class Listener(DataActor):
    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self.ids = config.ids

    def on_start(self) -> None:
        for i in self.ids:
            self.subscribe_instrument_close(i)
        self.clock.set_timer_ns("look", 1_000_000_000, callback=lambda _e: self.look())

    def look(self) -> None:
        for i in self.ids:
            found = self.cache.instrument(i)
            if found is not None:
                Sink.instruments[str(i)] = found

    def on_instrument_close(self, close: Any) -> None:
        Sink.closes[str(close.instrument_id)] = float(close.close_price)


def listen(markets: list[tuple[str, str]], until: Any, limit_s: float, **cfg: Any):
    """Run a data-only node until `until()` or the limit."""
    ids = [InstrumentId.from_str(f"{c}-{a}.POLYMARKET") for c, a in markets]
    config = PolymarketDataClientConfig(
        instrument_config=PolymarketInstrumentProviderConfig(load_ids=ids), **cfg
    )
    node = (
        LiveNode.builder("CHECK", TraderId.from_str("CHECK-001"), Environment.LIVE)
        .add_data_client(None, PolymarketDataClientFactory(), config)
        .build()
    )
    node.add_actor(Listener(Config(ids=ids)))
    handle = node.handle()

    def stop() -> None:
        end = time.monotonic() + limit_s
        while time.monotonic() < end and not until():
            time.sleep(0.5)
        handle.stop()

    threading.Thread(target=stop, daemon=True).start()
    node.run()


# --- row 7 ---------------------------------------------------------------------


def replay() -> dict[str, list[float]]:
    """Serve recorded markets as open, then as resolved. The two markets with a
    winner are the control: without their closes the 50/50 result says nothing."""
    cases = json.loads((HERE / "fixtures" / "resolved_markets.json").read_text())
    ended = datetime.now(UTC) - timedelta(seconds=30)
    for m in cases.values():
        m["endDate"] = ended.strftime("%Y-%m-%dT%H:%M:%SZ")
        m.pop("gameStartTime", None)
    began = time.monotonic()

    class Gamma(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            resolved = time.monotonic() - began > 8
            rows = []
            for m in cases.values():
                row = dict(m)
                if not resolved:
                    row.update(closed=False, active=True, outcomePrices='["0.5","0.5"]')
                    row["acceptingOrders"] = True
                    if row.get("resolutionStatus"):
                        row["resolutionStatus"] = "active"
                if m["conditionId"] in self.path or "condition" not in self.path:
                    rows.append(row)
            paged = {"markets": rows, "next_cursor": None}
            body = json.dumps(paged if "/keyset" in self.path else rows).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a: Any) -> None:
            print("gamma", self.path[:160])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Gamma)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ.pop("HTTPS_PROXY", None)
    ids = {
        name: [
            (m["conditionId"], str(a))
            for a in (
                json.loads(m["clobTokenIds"])
                if m["version"] == "v1"
                else (
                    json.loads(m["positionIds"])
                    if isinstance(m["positionIds"], str)
                    else m["positionIds"]
                )
            )
        ]
        for name, m in cases.items()
    }
    listen(
        [x for pair in ids.values() for x in pair],
        lambda: False,
        40,
        base_url_gamma=f"http://127.0.0.1:{server.server_port}",
        resolve_poll_interval_secs=3,
        resolve_poll_grace_secs=0,
        resolve_poll_max_wait_secs=24 * 3600,
        subscribe_new_markets=False,
    )
    server.shutdown()
    return {
        name: [
            Sink.closes[k]
            for c, a in pair
            if (k := f"{c}-{a}.POLYMARKET") in Sink.closes
        ]
        for name, pair in ids.items()
    }


# --- row 8 ---------------------------------------------------------------------


class Taker(Strategy):
    """Buys a fixed size at each quote it sees, in the simulator."""

    target: Any = None

    def on_start(self) -> None:
        self.subscribe_quotes(self.target)

    def on_quote(self, _quote: Any) -> None:
        self.submit_order(
            self.order_factory.market(
                instrument_id=self.target,
                order_side=OrderSide.BUY,
                quantity=Sink.instruments[str(self.target)].make_qty(SHARES),
            )
        )

    def on_order_filled(self, event: Any) -> None:
        paid = event.commission
        Sink.fees.setdefault(str(event.instrument_id), []).append(
            (float(event.last_px), float(paid.as_decimal()) if paid else 0.0)
        )


def simulate(instrument: Any) -> None:
    engine = BacktestEngine(BacktestEngineConfig(bypass_logging=True))
    engine.add_venue(
        venue=instrument.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        starting_balances=[Money(1_000_000.0, instrument.quote_currency)],
        fee_model=PolymarketFeeModel(),
    )
    engine.add_instrument(instrument)
    size = Quantity(1000.0, instrument.size_precision)
    engine.add_data(
        [
            QuoteTick(
                instrument.id,
                instrument.make_price(p - 0.01),
                instrument.make_price(p),
                size,
                size,
                n * 1_000_000_000,
                n * 1_000_000_000,
            )
            for n, p in enumerate(PRICES, start=1)
        ]
    )
    taker = type("T", (Taker,), {"target": instrument.id})()
    engine.add_strategy(taker)
    engine.run()
    engine.dispose()


def fees(folder: Path) -> list[dict[str, Any]]:
    markets = common.load_markets(folder / "markets.json")
    first = [(m["condition_id"], m["asset_ids"][0]) for m in markets]
    listen(
        first,
        lambda: len(Sink.instruments) == len(first),
        30,
        proxy_url=os.environ.get("HTTPS_PROXY"),
        subscribe_new_markets=False,
    )
    out = []
    for m, (c, a) in zip(markets, first, strict=True):
        key = f"{c}-{a}.POLYMARKET"
        found = Sink.instruments.get(key)
        if found is not None:
            simulate(found)
        out.append(
            {
                "id": m["id"],
                "slug": m["slug"],
                "loaded": found is not None,
                "schedule": (found.info or {}).get("fee_schedule") if found else None,
                "fees": Sink.fees.get(key, []),
                "shares": SHARES,
            }
        )
    return out


if __name__ == "__main__":
    target = Path(sys.argv[1])
    got = fees(target)
    (target / "nautilus_fees.json").write_text(json.dumps(got, indent=1, default=str))
    print(json.dumps(got[:3], indent=1, default=str))
    Sink.instruments.clear()
    closes = replay()
    (target / "nautilus_replay.json").write_text(json.dumps(closes, indent=1))
    print("REPLAY", closes)
