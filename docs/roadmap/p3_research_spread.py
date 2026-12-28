"""How many different markets a day's research budget reaches, spent as markets come or
spread over the day (pre-p3-changes.md §5). Made-up list, no network, no database.

    python docs/roadmap/p3_research_spread.py

Taken from the code: a scan goes through the markets by volume, and one whose report has
expired is researched again in its old place (`run_scan`). A report lives 6 hours, or 1
hour when the market closes within a day (`ttl_seconds_for_end_date`). Simplified: the
order by volume does not change during the day, and no price move ends a report early.
"""

import random
from itertools import count

ELIGIBLE, BUDGET, CYCLES = 80, 16, 24


def day(spread: bool, ttl_hours: int, new_first: bool = False) -> tuple[int, int]:
    """(runs, different markets) of one day with a cycle every hour."""
    made: dict[int, int] = {}
    runs = 0
    for hour in range(CYCLES):
        allowed = -(-BUDGET * (hour + 1) // CYCLES) if spread else BUDGET
        wanted = [
            m for m in range(ELIGIBLE) if m not in made or hour - made[m] >= ttl_hours
        ]
        if new_first:
            wanted.sort(key=lambda m: m in made)
        for m in wanted[: allowed - runs]:
            made[m] = hour
            runs += 1
    return runs, len(made)


if __name__ == "__main__":
    print(f"{ELIGIBLE} eligible markets, {BUDGET} runs a day, one cycle an hour")
    for ttl in (6, 1):
        for name, args in (
            ("as they come (today)", (False, ttl)),
            ("spread over the day", (True, ttl)),
            ("spread, new markets first", (True, ttl, True)),
        ):
            runs, different = day(*args)
            print(f"report lives {ttl} h, {name}: {runs} runs, {different} markets")


def days(change: float, first: str = "", n: int = 200) -> tuple[float, float]:
    """(new markets, new events) a day among the runs, over many days: 31 events with 56
    markets on average, as in the rehearsal's scans, each open 1 to 7 days. `change` is
    the share of events whose place in the volume order is drawn again each day."""
    r = random.Random(0)
    ids = count()

    def event() -> dict[str, float]:
        markets = 1 if r.random() < 0.55 else r.choice([2, 3, 4])
        return {
            "id": next(ids),
            "left": r.randint(1, 7),
            "volume": r.random(),
            "markets": markets,
        }

    live = [event() for _ in range(31)]
    seen: set[tuple[float, int]] = set()
    seen_events: set[float] = set()
    new_markets = new_events = 0
    for d in range(-20, n):  # the first 20 days only fill the list
        order = [
            (e["id"], i)
            for e in sorted(live, key=lambda e: -e["volume"])
            for i in range(int(e["markets"]))
        ]
        if first == "market":
            order.sort(key=lambda m: m in seen)
        elif first == "event":  # one market of each new event, then the rest
            order.sort(key=lambda m: m[0] in seen_events or m[1] > 0)
        today = order[:BUDGET]
        if d >= 0:
            new_markets += len(set(today) - seen)
            new_events += len({m[0] for m in today} - seen_events)
        seen |= set(today)
        seen_events |= {m[0] for m in today}
        for i, e in enumerate(live):
            e["left"] -= 1
            if e["left"] <= 0:
                live[i] = event()
            elif r.random() < change:
                e["volume"] = r.random()
    return new_markets / n, new_events / n


if __name__ == "__main__":
    print("\nMany days, 16 runs a day: new markets / new events a day")
    for change in (0.0, 0.3, 1.0):
        cells = [
            f"{name} {m:.1f} / {e:.1f}"
            for name, (m, e) in (
                ("today", days(change)),
                ("new markets first", days(change, "market")),
                ("new events first", days(change, "event")),
            )
        ]
        print(f"order drawn again {change:.0%} a day: " + " | ".join(cells))
