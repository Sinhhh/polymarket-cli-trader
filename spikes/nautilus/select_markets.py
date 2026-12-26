"""Pick the 20 markets of a run and freeze them (§3).

    python select_markets.py --out DIR --ends-within-hours 72

Runs once per run: it refuses to replace a list that exists."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

GAMMA = "https://gamma-api.polymarket.com/markets"
WANT = {"ending": 10, "high volume": 5, "quiet": 5, "V1": 5, "V2": 5, "neg-risk": 3}
TOTAL = 20


def fetch(pages: int, **params: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with httpx.Client(timeout=30) as http:
        for page in range(pages):
            q = {"active": "true", "closed": "false", "limit": 100}
            r = http.get(GAMMA, params={**q, "offset": page * 100, **params})
            r.raise_for_status()
            out += r.json()
    return out


def parse(m: dict[str, Any]) -> dict[str, Any] | None:
    version = {"v1": 1, "v2": 2}.get(str(m.get("version")))
    raw = m.get("clobTokenIds" if version == 1 else "positionIds")
    ids = json.loads(raw) if isinstance(raw, str) else raw
    if version is None or not ids or len(ids) != 2 or not m.get("acceptingOrders"):
        return None
    if not (m.get("bestBid") and m.get("bestAsk")):
        return None
    events = m.get("events") or [{}]
    return {
        "id": str(m["id"]),
        "slug": m["slug"],
        "event": str(events[0].get("id") or m["id"]),
        "condition_id": m["conditionId"],
        "version": version,
        "asset_ids": [str(i) for i in ids],
        "tick_size": m.get("orderPriceMinTickSize"),
        "neg_risk": bool(m.get("negRisk")),
        "end_date": m.get("endDate"),
        "volume_24h": float(m.get("volume24hr") or 0),
    }


def pick(groups: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """One market per event. Inside a group, first whatever is still short."""
    chosen: list[dict[str, Any]] = []
    events: set[str] = set()
    for name, pool in groups.items():
        for _ in range(WANT[name]):
            count = counts(chosen)

            def need(
                m: dict[str, Any], c: dict[str, int] = count, quota: str = name
            ) -> int:
                half = WANT[quota] // 2
                same = [x for x in chosen if x["group"] == quota]
                balance = sum(x["version"] == m["version"] for x in same) < half
                short = c[f"V{m['version']}"] < WANT[f"V{m['version']}"]
                neg = m["neg_risk"] and c["neg-risk"] < WANT["neg-risk"]
                return 2 * balance + short + neg

            free = [m for m in pool if m["event"] not in events]
            if not free:
                break
            best = max(free, key=need)  # max keeps the pool's order on a tie
            chosen.append({**best, "group": name})
            events.add(best["event"])
    return chosen


def counts(ms: list[dict[str, Any]]) -> dict[str, int]:
    out = {g: sum(m.get("group") == g for m in ms) for g in list(WANT)[:3]}
    for v in (1, 2):
        out[f"V{v}"] = sum(m["version"] == v for m in ms)
    return {**out, "neg-risk": sum(m["neg_risk"] for m in ms)}


def main() -> None:
    a = argparse.ArgumentParser()
    a.add_argument("--out", type=Path, required=True)
    a.add_argument("--ends-within-hours", type=float, required=True)
    args = a.parse_args()
    path = args.out / "markets.json"
    if path.exists():
        raise SystemExit(f"{path} exists: the list of a run is frozen")
    args.out.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    until = now + timedelta(hours=args.ends_within_hours)
    iso = "%Y-%m-%dT%H:%M:%SZ"

    def usable(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [m for m in map(parse, raw) if m]

    by_volume = {"order": "volume24hr", "ascending": "false"}
    top = usable(fetch(5, **by_volume))
    ending = usable(
        fetch(
            5,
            end_date_min=(now - timedelta(hours=2)).strftime(iso),
            end_date_max=until.strftime(iso),
            **by_volume,
        )
    )
    later = usable(fetch(5, end_date_min=until.strftime(iso), liquidity_num_min=100))
    quiet = sorted(
        (m for m in later if m["volume_24h"] < 500), key=lambda m: -m["volume_24h"]
    )
    chosen = pick({"ending": ending, "high volume": top, "quiet": quiet})
    have = counts(chosen)
    for name, n in WANT.items():
        print(
            f"{name:<12} {have[name]:>3} of {n}{'' if have[name] >= n else '  SHORT'}"
        )
    print(f"{'total':<12} {len(chosen):>3} of {TOTAL}")
    path.write_text(
        json.dumps({"picked": now.isoformat(), "markets": chosen}, indent=1)
    )


if __name__ == "__main__":
    main()
