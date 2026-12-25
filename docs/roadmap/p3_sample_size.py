"""The sample-size calculation behind docs/roadmap/p3-evidence-plan.md.

    python docs/roadmap/p3_sample_size.py      (standard library only, under a minute)

It simulates the plan's one read on made-up bets. No recorded result goes in, so it
says nothing about whether pmbot has an edge, only how many events it takes to see
one of a given size, and how often the 20% drawdown limit ends the run first.

One event: 1 position (80%) or 2 positions that win or lose together (20%). Entry
price uniform on 0.15 to 0.85. The model claims a net edge uniform on 5pp to 15pp;
the true net edge is the scenario. Ten events are open at once under today's settings and
30 under the plan's; one of them, at random, resolves before the next is opened. Stake: half Kelly on the claimed edge
over the cash at hand, at most 10% of that cash and the per-order cap. Held to
resolution."""

from __future__ import annotations

import math
import random
from concurrent.futures import ProcessPoolExecutor
from statistics import NormalDist

HOLDOUT = 0.2
ERROR = 0.04  # two-sided error of the read's interval: 96%
FLOOR = 0.03  # minimum net return
MAX_DRAWDOWN = 0.2
BANKROLL = 1000.0
RUNS = 1500  # per row
# label: (per-order cap in dollars on a $1,000 bankroll, events open at once)
SETTINGS = {
    "today (10%)": (100.0, 10),
    "2%": (20.0, 30),
    "1%, the plan": (10.0, 30),
}

Event = tuple[float, float]  # net P&L, stake


def event(rng: random.Random, edge: float, cash: float, cap: float) -> Event:
    pnl = stake = 0.0
    u = rng.random()  # shared: the positions of one event resolve together
    for _ in range(1 if rng.random() < 0.8 else 2):
        price = rng.uniform(0.15, 0.85)
        claimed = min(rng.uniform(0.05, 0.15), 0.99 - price)
        cost = min((0.5 * claimed / (1 - price)) * cash, 0.1 * cash, cap)
        won = u < min(max(price + edge, 0.0), 1.0)
        pnl += cost / price - cost if won else -cost
        stake += cost
    return pnl, stake


def net_return(rows: list[Event]) -> float:
    return sum(p for p, _ in rows) / sum(s for _, s in rows)


def lower(rows: list[Event]) -> float:
    """Lower end of the interval of net return, clustered by event."""
    n = len(rows)
    total = sum(s for _, s in rows)
    r = net_return(rows)
    var = sum((p - r * s) ** 2 for p, s in rows) * n / (n - 1)
    return r - NormalDist().inv_cdf(1 - ERROR / 2) * math.sqrt(var) / total


def one_run(
    rng: random.Random, n: int, edge: float, cap: float, slots: int
) -> tuple[bool, bool]:
    """(passes the read, stopped by the drawdown limit before n events)."""
    cash = peak = equity = BANKROLL
    open_: list[Event] = []
    done: list[Event] = []
    while len(done) < n:
        while len(open_) < slots:
            e = event(rng, edge, cash, cap)
            open_.append(e)
            cash -= e[1]
        pnl, stake = open_.pop(rng.randrange(slots))
        done.append((pnl, stake))
        cash += stake + pnl
        equity += pnl
        peak = max(peak, equity)
        if equity <= (1 - MAX_DRAWDOWN) * peak:
            return False, True
    main: list[Event] = []
    held: list[Event] = []
    for row in done:
        (held if rng.random() < HOLDOUT else main).append(row)
    ok = lower(main) > 0 and net_return(main) >= FLOOR and net_return(held) > 0
    return ok, False


def row(args: tuple[str, int, float]) -> str:
    name, n, edge = args
    cap, slots = SETTINGS[name]
    rng = random.Random(f"{name}/{n}/{edge}")
    got = [one_run(rng, n, edge, cap, slots) for _ in range(RUNS)]
    passed, stopped = (sum(x[i] for x in got) / RUNS for i in range(2))
    return f"| {name} | {n} | {edge * 100:+.0f}pp | {passed:.1%} | {stopped:.0%} |"


def main() -> None:
    print(
        "| Order cap, share of bankroll | Events | True net edge | Passes | Stopped by drawdown |"
    )
    print("|---|---|---|---|---|")
    jobs = [
        (name, n, edge)
        for name in SETTINGS
        for n in (150, 300, 600, 900)
        for edge in (0.0, 0.03, 0.05, 0.08)
    ]
    with ProcessPoolExecutor() as pool:
        for line in pool.map(row, jobs):
            print(line)


if __name__ == "__main__":
    main()
