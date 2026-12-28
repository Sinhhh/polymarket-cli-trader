"""How many different markets a day's research budget reaches, spent as markets come or
spread over the day (pre-p3-changes.md §5). Made-up list, no network, no database.

    python docs/roadmap/p3_research_spread.py

Taken from the code: a scan goes through the markets by volume, and one whose report has
expired is researched again in its old place (`run_scan`). A report lives 6 hours, or 1
hour when the market closes within a day (`ttl_seconds_for_end_date`). Simplified: the
order by volume does not change during the day, and no price move ends a report early.
"""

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
