"""Process R: what pmbot itself sees, once a minute.   python record_rest.py DIR"""

from __future__ import annotations

import common

common.check_environment(needs_home=True)

import sys  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

from pmbot.eval.settle import payout_reading  # noqa: E402
from pmbot.polymarket.public import (  # noqa: E402
    fetch_markets_by_ids,
    fetch_order_books,
)

common.check_environment(needs_home=True)

EVERY_S = 60
RESOLVE_EVERY = 5  # in samples


def sample(w: common.Writer, assets: list[str]) -> None:
    sent = common.now_ms()
    try:
        books = fetch_order_books(assets)
    except Exception as e:  # noqa: BLE001 - recorded, the next sample goes on
        w.write("error", error=f"{type(e).__name__}: {e}"[:200])
        return
    got = common.now_ms()
    for asset, b in books.items():
        w.write(
            "book",
            asset,
            ts_recv_ms=got,
            rest_request_ts_ms=sent,
            rest_receive_ts_ms=got,
            rest_book_ts_ms=int(b.timestamp * 1000) if b.timestamp else None,
            bids=common.trim([x.price, x.size] for x in b.bids),
            asks=common.trim([x.price, x.size] for x in b.asks),
        )


def resolve(w: common.Writer, markets: list[dict], done: set[str]) -> None:
    left = {m["id"]: m for m in markets if m["id"] not in done}
    found = fetch_markets_by_ids(list(left), closed=None)
    if found.error:
        w.write("error", error=found.error)
    for mid, m in found.markets.items():
        pays = {1.0: 1.0, 0.0: 0.0, "split": 0.5}.get(payout_reading(m))
        if pays is None:
            continue
        done.add(mid)
        yes, no = left[mid]["asset_ids"]
        w.write("close", yes, payout=pays)
        w.write("close", no, payout=1 - pays)


def main(folder: Path) -> None:
    markets = common.load_markets(folder / "markets.json")
    assets = [a for m in markets for a in m["asset_ids"]]
    w = common.Writer(folder, "rest")
    done: set[str] = set()
    n, due = 0, time.monotonic()
    while True:
        sample(w, assets)
        if n % RESOLVE_EVERY == 0:
            resolve(w, markets, done)
        w.heartbeat()
        n += 1
        due += EVERY_S
        time.sleep(max(0.0, due - time.monotonic()))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
