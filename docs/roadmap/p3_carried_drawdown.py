"""What a drawdown carried over from the rehearsal does to the plan's one read.

    python docs/roadmap/p3_carried_drawdown.py      (standard library only, seconds)

The simulation of p3_sample_size.py at 1% orders and 600 events, except that the
account already stands below its highest value when the epoch starts. Made-up bets
only; no recorded result goes in."""

from __future__ import annotations

import random
from concurrent.futures import ProcessPoolExecutor

import p3_sample_size as p3

EVENTS = 600
CAP, SLOTS = p3.SETTINGS["1%, the plan"]


def one_run(rng: random.Random, edge: float, used: float) -> tuple[bool, bool]:
    """(passes the read, stopped by the drawdown limit before the last event)."""
    cash = equity = p3.BANKROLL
    peak = p3.BANKROLL / (1 - used)
    open_: list[p3.Event] = []
    done: list[p3.Event] = []
    while len(done) < EVENTS:
        while len(open_) < SLOTS:
            e = p3.event(rng, edge, cash, CAP)
            open_.append(e)
            cash -= e[1]
        pnl, stake = open_.pop(rng.randrange(SLOTS))
        done.append((pnl, stake))
        cash += stake + pnl
        equity += pnl
        peak = max(peak, equity)
        if equity <= (1 - p3.MAX_DRAWDOWN) * peak:
            return False, True
    main: list[p3.Event] = []
    held: list[p3.Event] = []
    for row in done:
        (held if rng.random() < p3.HOLDOUT else main).append(row)
    ok = p3.lower(main) > 0 and p3.net_return(main) >= p3.FLOOR
    return ok and p3.net_return(held) > 0, False


def row(args: tuple[float, float]) -> str:
    used, edge = args
    rng = random.Random(f"{used}/{edge}")
    got = [one_run(rng, edge, used) for _ in range(p3.RUNS)]
    passed, stopped = (sum(x[i] for x in got) / p3.RUNS for i in range(2))
    return f"| {used:.0%} | {edge * 100:+.0f}pp | {passed:.1%} | {stopped:.0%} |"


def main() -> None:
    print("| Drawdown at the start | True net edge | Passes | Stopped by drawdown |")
    print("|---|---|---|---|")
    jobs = [
        (used, edge)
        for used in (0.0, 0.02, 0.05, 0.08, 0.12)
        for edge in (0.0, 0.03, 0.05, 0.08)
    ]
    with ProcessPoolExecutor() as pool:
        for line in pool.map(row, jobs):
            print(line)


if __name__ == "__main__":
    main()
