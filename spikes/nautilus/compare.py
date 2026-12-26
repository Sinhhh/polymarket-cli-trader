"""Offline comparison and report. Standard library only.

    python compare.py <recording folder>

The rules are §4, §5 and §8 of docs/roadmap/nautilus-data-spike.md."""

from __future__ import annotations

import json
import statistics
import sys
import zlib
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from common import USD

Row = dict[str, Any]
TOLERANCE_MS = 2000
SLOW_MS = 2000
SILENT_MS = 15_000  # heartbeats come every 10 s
RECOVERY_MS = {"cut": 60_000, "freeze": 60_000, "kill": 120_000}
NOTICE_MS = 90_000
NOT_COUNTED_MS = 60_000  # after a forced fault, for rows 1 and 2
RESOLUTION_WAIT_MS = 30 * 60_000
MIN_COMPARABLE, MIN_ACTIVE = 5000, 1000


def _lines(path: Path) -> Iterator[bytes]:
    """Everything a killed writer managed to flush."""
    z, rest = zlib.decompressobj(wbits=31), b""
    with path.open("rb") as f:
        while chunk := f.read(1 << 16):
            before = z.copy()
            broken = False
            try:
                out = z.decompress(chunk)
            except zlib.error:
                z, out, broken = before, b"", True
                try:
                    for b in chunk:
                        out += z.decompress(bytes([b]))
                except zlib.error:
                    pass
            *done, rest = (rest + out).split(b"\n")
            yield from done
            if broken:
                break
    if rest:
        yield rest


def _rows(folder: Path, source: str, torn: list[int]) -> Iterator[Row]:
    for path in sorted(folder.glob(f"{source}-*.jsonl.gz")):
        for text in _lines(path):
            try:
                yield json.loads(text)
            except ValueError:
                torn[0] += 1


def read(folder: Path, source: str) -> tuple[list[Row], int]:
    """Rows, and how many lines were torn (a killed writer can leave one)."""
    torn = [0]
    return list(_rows(folder, source, torn)), torn[0]


def read_stream(folder: Path, source: str) -> tuple[list[Row], list[int]]:
    """Rows without books whose compared prices did not change, and every
    delivery delay. Heartbeats still show when the process was silent."""
    out: list[Row] = []
    delays: list[int] = []
    last: dict[str, Any] = {}
    for r in _rows(folder, source, [0]):
        if r["kind"] == "book":
            if r.get("ts_event_ms"):
                delays.append(r["ts_recv_ms"] - r["ts_event_ms"])
            key = _key(r)
            if last.get(r["asset_id"]) == key:
                continue
            last[r["asset_id"]] = key
            r = {k: r[k] for k in ("kind", "asset_id", "ts_recv_ms")} | {"key": key}
        elif r["kind"] == "gap":
            last.clear()
        out.append(r)
    return out, delays


# --- one stream's view over time ------------------------------------------------


class Timeline:
    """What a stream claimed about each book, by local receipt time."""

    def __init__(self, rows: list[Row]) -> None:
        rows = sorted(rows, key=lambda r: r["ts_recv_ms"])
        self.end = rows[-1]["ts_recv_ms"] if rows else 0
        breaks: list[tuple[int, Row | None]] = []
        books: dict[str, list[tuple[int, Row | None]]] = defaultdict(list)
        last = None
        for r in rows:
            t = r["ts_recv_ms"]
            if last is not None and t - last > SILENT_MS:
                breaks.append((last + SILENT_MS, None))
            last = t
            if r["kind"] == "book":
                books[r["asset_id"]].append((t, r))
            elif r["kind"] == "gap":
                if r["asset_id"] is None:
                    breaks.append((t, None))
                else:
                    books[r["asset_id"]].append((t, None))
        if last is not None:
            breaks.append((last + SILENT_MS, None))
        self._states = {
            a: sorted(s + breaks, key=lambda x: x[0]) for a, s in books.items()
        }
        self._times = {a: [t for t, _ in s] for a, s in self._states.items()}

    def at(self, asset: str, t: int) -> Row | None:
        i = bisect_right(self._times.get(asset, []), t)
        return self._states[asset][i - 1][1] if i else None

    def within(self, asset: str, start: int, end: int) -> list[Row]:
        """Valid states in force at any moment of the window."""
        times = self._times.get(asset, [])
        i, j = bisect_right(times, start), bisect_right(times, end)
        states = self._states.get(asset, [])[max(i - 1, 0) : j]
        return [s for _, s in states if s is not None]

    def nearest(self, asset: str, r: Row, tick: float) -> int | None:
        """For diagnosis: when the stream had the REST book, nearest to the
        request, within 10 minutes."""
        t = r["rest_request_ts_ms"]
        times, states = self._times[asset], self._states[asset]
        first, best = max(bisect_right(times, t - 600_000) - 1, 0), None
        for k in range(first, bisect_right(times, t + 600_000)):
            state = states[k][1]
            if state is None or not same(r, state, tick):
                continue
            until = times[k + 1] if k + 1 < len(times) else self.end
            off = times[k] - t if times[k] > t else min(until - t, 0)
            if best is None or abs(off) < abs(best):
                best = off
        return best

    def invalid_within(self, asset: str, start: int, end: int) -> bool:
        times = self._times.get(asset, [])
        i, j = bisect_right(times, start), bisect_right(times, end)
        states = self._states.get(asset, [])[max(i - 1, 0) : j]
        return not states or any(s is None for _, s in states)


# --- equality -------------------------------------------------------------------


def average_price(levels: list[list[float]]) -> float | None:
    """Average price of a $15 order; None when the side is too thin."""
    usd = shares = 0.0
    for price, size in levels:
        take = min(size, (USD - usd) / price)
        usd, shares = usd + take * price, shares + take
        if usd >= USD - 1e-9:
            return usd / shares
    return None


def _key(r: Row) -> list[float | None]:
    if "key" in r:
        return r["key"]
    return [
        r["bids"][0][0] if r["bids"] else None,
        r["asks"][0][0] if r["asks"] else None,
        average_price(r["asks"]),
        average_price(r["bids"]),
    ]


def same(a: Row, b: Row, tick: float) -> bool:
    for x, y in zip(_key(a), _key(b), strict=True):
        if (x is None) != (y is None):
            return False
        if x is not None and y is not None and abs(x - y) > tick / 2 + 1e-9:
            return False
    return True


def tick_now(r: Row, listed: float) -> float:
    """The tick at this sample: it gets finer near 0 and 1, and the frozen
    market list does not follow."""
    prices = [p for side in (r["bids"], r["asks"]) for p, _ in side]
    for tick in (0.1, 0.01, 0.001, 0.0001):
        if tick <= listed + 1e-9 and all(
            abs(p / tick - round(p / tick)) < 1e-6 for p in prices
        ):
            return tick
    return min(listed, 0.0001)


# --- rows 1 and 2 -----------------------------------------------------------------


@dataclass
class Score:
    samples: int = 0
    slow: int = 0
    in_fault: int = 0
    comparable: int = 0
    matched: int = 0
    matched_strict: int = 0
    active: int = 0
    active_matched: int = 0
    persistent: list[Row] = field(default_factory=list)
    mismatches: list[Row] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        return self.comparable / self.samples if self.samples else 0.0


def _in_fault(t: int, faults: list[Row]) -> bool:
    return any(
        f["start_ms"] - SLOW_MS <= t <= f["end_ms"] + NOT_COUNTED_MS for f in faults
    )


def score(
    rests: list[Row], stream: list[Row], faults: list[Row], ticks: dict[str, float]
) -> Score:
    out, line = Score(), Timeline(stream)
    by_asset: dict[str, list[Row]] = defaultdict(list)
    for r in rests:
        if r["kind"] == "book":
            by_asset[r["asset_id"]].append(r)
    for asset, samples in by_asset.items():
        previous: Row | None = None
        wrong_before: Row | None = None
        for r in sorted(samples, key=lambda r: r["rest_request_ts_ms"]):
            start, end = r["rest_request_ts_ms"], r["rest_receive_ts_ms"]
            active = previous is not None and (r["bids"], r["asks"]) != (
                previous["bids"],
                previous["asks"],
            )
            previous = r
            if end - start > SLOW_MS:
                out.slow += 1
                continue
            if _in_fault(start, faults):
                out.in_fault += 1
                wrong_before = None
                continue
            out.samples += 1
            states = line.within(asset, start - TOLERANCE_MS, end + TOLERANCE_MS)
            if not states or not line.within(asset, start, end):
                wrong_before = None  # no valid book while the request ran
                continue
            tick = tick_now(r, ticks[asset])
            ok = any(same(r, s, tick) for s in states)
            out.comparable += 1
            out.matched += ok
            out.active += active
            out.active_matched += active and ok
            out.matched_strict += any(
                same(r, s, tick) for s in line.within(asset, start, end)
            )
            if ok:
                wrong_before = None
                continue
            found = {
                "asset_id": asset,
                "ts_ms": start,
                "rest": _key(r),
                "stream": _key(states[-1]),
                "same_ms": line.nearest(asset, r, tick),
            }
            out.mismatches.append(found)
            if wrong_before is not None:
                out.persistent.append(found)
            wrong_before = r
    return out


# --- rows 3 to 5 --------------------------------------------------------------------


def recovery(
    fault: Row, rests: list[Row], stream: list[Row], ticks: dict[str, float]
) -> Row:
    """Whether every book was valid and right again in time. `ok` is None when
    no REST sample after the deadline can tell."""
    deadline = fault["end_ms"] + RECOVERY_MS[fault["type"]]
    line = Timeline(stream)
    first: dict[str, Row] = {}
    for r in sorted(rests, key=lambda r: r.get("rest_request_ts_ms", 0)):
        if r["kind"] != "book" or r["rest_request_ts_ms"] < deadline:
            continue
        # A second sample would measure a later moment, not this recovery.
        if r["rest_request_ts_ms"] <= deadline + 120_000:
            first.setdefault(r["asset_id"], r)
    bad: dict[str, str] = {}
    for asset, r in first.items():
        states = line.within(
            asset,
            r["rest_request_ts_ms"] - TOLERANCE_MS,
            r["rest_receive_ts_ms"] + TOLERANCE_MS,
        )
        if fault["type"] == "freeze" and not line.invalid_within(
            asset, fault["start_ms"], fault["start_ms"] + NOTICE_MS
        ):
            bad[asset] = "freeze not noticed"
        elif line.at(asset, deadline) is None:
            bad[asset] = "no valid book at the deadline"
        elif not any(same(r, s, tick_now(r, ticks[asset])) for s in states):
            bad[asset] = "wrong book after recovery"
    return {
        "type": fault["type"],
        "start_ms": fault["start_ms"],
        "books": len(first),
        "bad": bad,
        "ok": not bad if first else None,
    }


# --- row 6 ----------------------------------------------------------------------------


def resolutions(rests: list[Row], stream: list[Row]) -> dict[str, list[str]]:
    truth: dict[str, Row] = {}
    for r in sorted(rests, key=lambda r: r["ts_recv_ms"]):
        if r["kind"] == "close":  # each session reports it again: keep the first
            truth.setdefault(r["asset_id"], r)
    watching = sorted(r["ts_recv_ms"] for r in rests if r["kind"] == "heartbeat")
    got = {r["asset_id"]: r["payout"] for r in stream if r["kind"] == "close"}
    times = sorted(r["ts_recv_ms"] for r in stream)
    out: dict[str, list[str]] = {
        k: []
        for k in [
            "equal",
            "false",
            "missed",
            "too_recent",
            "while_off",
            "split_unresolved",
        ]
    }
    for asset, r in truth.items():
        t = r["ts_recv_ms"]
        i = bisect_right(times, t)
        # Seen in the first look of a session: it resolved before that session.
        k = bisect_right(watching, t)
        watched = k > 0 and t - watching[k - 1] <= 90_000
        running = watched and any(
            abs(times[k] - t) <= SILENT_MS for k in (i - 1, i) if 0 <= k < len(times)
        )
        if asset in got:
            out["equal" if got[asset] == r["payout"] else "false"].append(asset)
        elif r["payout"] == 0.5:
            out["split_unresolved"].append(asset)
        elif not running:
            out["while_off"].append(asset)
        elif times[-1] - t < RESOLUTION_WAIT_MS:
            out["too_recent"].append(asset)
        else:
            out["missed"].append(asset)
    return out


# --- report ---------------------------------------------------------------------------


def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.2f}%" if b else "n/a"


def _verdict(ok: bool | None) -> str:
    return "inconclusive" if ok is None else "pass" if ok else "FAIL"


def resources(stream: list[Row]) -> dict[str, Any]:
    """Peak memory, CPU over all process starts, and for each process that ran
    long enough the growth after its first hour."""
    runs: list[list[Row]] = [[]]
    for r in stream:
        if r["kind"] == "gap" and r.get("reason") == "start":
            runs.append([])
        elif r["kind"] == "heartbeat":
            runs[-1].append(r)
    growth = []
    for beats in filter(None, runs):
        late = [
            b for b in beats if b["ts_recv_ms"] >= beats[0]["ts_recv_ms"] + 3_600_000
        ]
        if len(late) > 1:
            growth.append(late[-1]["rss_mb"] / late[0]["rss_mb"] - 1)
    return {
        "peak_mb": max((b["rss_mb"] for run in runs for b in run), default=0),
        "cpu_s": sum(run[-1]["cpu_s"] for run in runs if run),
        "growth": growth,
    }


def _delays(d: list[int]) -> str:
    if not d:
        return "n/a"
    d.sort()
    return f"median {statistics.median(d):.0f} ms, 95th {d[int(len(d) * 0.95)]} ms"


def _log(path: Path) -> list[Row]:
    return [json.loads(x) for x in path.read_text().splitlines()]


def report(folder: Path) -> str:
    info = json.loads((folder / "markets.json").read_text())["markets"]
    ticks = {a: m["tick_size"] or 0.01 for m in info for a in m["asset_ids"]}
    version = {a: m["version"] for m in info for a in m["asset_ids"]}
    rests, torn = read(folder, "rest")
    log = folder / "faults.jsonl"
    events = _log(log) if log.exists() else []
    faults = [f for f in events if f["kind"] == "fault"]
    exits = [f for f in events if f["kind"] == "exit"]
    out = [
        f"# {folder.name}",
        f"markets {len(info)}, REST rows {len(rests)}, torn {torn}, "
        f"faults {len(faults)}, "
        f"REST errors {sum(r['kind'] == 'error' for r in rests)}",
    ]
    for name in ("nautilus", "sdk"):
        stream, delays = read_stream(folder, name)
        s = score(rests, stream, faults, ticks)
        enough = s.comparable >= MIN_COMPARABLE and s.active >= MIN_ACTIVE
        right = (
            s.matched >= 0.99 * s.comparable
            and s.active_matched >= 0.99 * s.active
            and not s.persistent
        )
        out += [
            f"\n## {name}: {len(delays)} book rows",
            f"1 books      {_verdict(False if not right else (True if enough else None))}"
            f": match {_pct(s.matched, s.comparable)} of {s.comparable}, "
            f"active {_pct(s.active_matched, s.active)} of {s.active}, "
            f"persistent {len(s.persistent)}, "
            f"no-tolerance {_pct(s.matched_strict, s.comparable)}, slow {s.slow}",
            f"2 coverage   {_verdict(s.coverage >= 0.95 if s.samples else None)}"
            f": {_pct(s.comparable, s.samples)} of {s.samples}",
        ]
        for i, (kind, wanted) in enumerate(
            (("cut", 10), ("freeze", 5), ("kill", 5)), start=3
        ):
            done = [
                recovery(f, rests, stream, ticks) for f in faults if f["type"] == kind
            ]
            known = [d for d in done if d["ok"] is not None]
            good = sum(d["ok"] for d in known)
            ok = False if good < len(known) else (True if good >= wanted else None)
            out.append(f"{i} {kind:<10} {_verdict(ok)}: {good} of {len(known)} good")
            for d in known:
                if d["bad"]:
                    why = sorted(set(d["bad"].values()))
                    out.append(
                        f"    at {d['start_ms']}: {len(d['bad'])} of {d['books']}"
                        f" books: {', '.join(why)}"
                    )
        r = resolutions(rests, stream)
        for v in (1, 2):
            n = {k: sum(version.get(a) == v for a in x) for k, x in r.items()}
            out.append(f"6 closes V{v}  {n} (outcome tokens)")
        use = resources(stream)
        crashed = sum(e["name"] == name for e in exits)
        steady = all(g < 0.10 for g in use["growth"]) and not crashed
        grown = ", ".join(f"{100 * g:.1f}%" for g in use["growth"]) or "too short"
        reasons: dict[str, int] = defaultdict(int)
        for x in stream:
            if x["kind"] == "gap":
                reasons[str(x.get("reason"))[:40]] += 1
        out += [
            f"9 stability  "
            f"{_verdict((True if use['growth'] else None) if steady else False)}"
            f": unexpected exits {crashed}, memory after the first hour {grown}, "
            f"peak {use['peak_mb']} MB, cpu {use['cpu_s']:.0f} s",
            f"  delay {_delays(delays)}; invalid marks {dict(reasons)}",
        ]
        for m in s.mismatches[:8]:
            out.append(
                f"  mismatch {m['asset_id'][:12]} at {m['ts_ms']}: "
                f"rest {m['rest']} stream {m['stream']}, same at {m['same_ms']} ms"
            )
    replay = folder / "nautilus_replay.json"
    if replay.exists():
        got = json.loads(replay.read_text())
        control = all(sorted(v) == [0, 1] for k, v in got.items() if "winner" in k)
        split = all(not v for k, v in got.items() if "split" in k)
        ok = split if control else None
        out.append(f"\n7 50/50 (nautilus) {_verdict(ok)}: {got}")
    return "\n".join(out)


if __name__ == "__main__":
    print(report(Path(sys.argv[1])))
