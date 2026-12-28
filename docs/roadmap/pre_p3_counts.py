"""Counts for pre-p3-changes.md, from pmbot's own database. Opens it read-only and prints
counts only: no price paid, no return, no P&L.

    python pre_p3_counts.py [path of polymarket-bot.db] [--show N]

--show N also prints, so that a person can judge them: N of the sentences the rule cuts, N
of what is left in results that lost one, and the titles of the results it drops. All of it
is public text. Run it with the Python that has pmbot installed.

The rule is pmbot's own, `research/crowd_text.py`. For a pmbot from before it, put that
file next to this one.
"""

from __future__ import annotations

import importlib.util
import random
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from pmbot.research.anchoring import _SENTENCE
from pmbot.utils.paths import app_path

RULE = Path(__file__).with_name("crowd_text.py")
if RULE.exists():
    spec = importlib.util.spec_from_file_location("pmbot.research.crowd_text", RULE)
    assert spec and spec.loader
    crowd_text = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = crowd_text
    spec.loader.exec_module(crowd_text)
else:
    from pmbot.research import crowd_text

DAY = 86_400


def sentences(text: str) -> Counter[str]:
    return Counter(s.strip() for s in _SENTENCE.split(text) if s.strip())


def share(n: int, of: int) -> str:
    return f"{n} of {of}" + (f" ({n / of:.0%})" if of else "")


def search_text(db: sqlite3.Connection, show: int) -> None:
    rows = db.execute(
        "SELECT report_id, title, snippet, url FROM research_evidence WHERE snippet IS NOT NULL"
    ).fetchall()
    n = Counter[str]()
    sites = Counter[str]()
    reports: set[int] = set()
    left_reports: set[int] = set()
    gone: list[str] = []
    left: list[str] = []
    dropped: list[str] = []
    for report, title, text, url in rows:
        c = crowd_text.cut_prices(text)
        by_title = crowd_text.states_price(title or "")
        n["sentences"] += sum(sentences(text[: crowd_text.READ_CHARS]).values())
        n["cut"] += c.cut
        n["with"] += c.cut > 0
        n["title"] += by_title
        n["empty"] += not c.text
        n["dropped"] += c.drop or by_title
        if c.cut:
            reports.add(report)
            sites[urlsplit(url).hostname or "?"] += 1
            gone += (sentences(text) - sentences(c.text)).elements()
        if c.drop or by_title:
            dropped.append(f"[{c.cut} cut] {title}")
        else:
            left_reports.add(report)
            if c.cut:
                left += sentences(c.text[: crowd_text.READ_CHARS]).elements()
    every = {r[0] for r in rows}
    print("Search results the model read, under the rule")
    print(f"  with a crowd price in the text: {share(n['with'], len(rows))}")
    print(f"  sentences cut:                  {share(n['cut'], n['sentences'])}")
    print(f"  with a price in the title:      {share(n['title'], len(rows))}")
    print(f"  nothing left:                   {share(n['empty'], len(rows))}")
    print(f"  dropped whole, for any reason:  {share(n['dropped'], len(rows))}")
    print(f"  reports with at least one:      {share(len(reports), len(every))}")
    print(
        f"  reports left without a result:  {share(len(every - left_reports), len(every))}"
    )
    print(f"  sites with cuts: {dict(sites.most_common(15))}")
    for name, found in (
        ("cut", gone),
        ("left in results that lost a sentence", left),
        ("dropped whole", dropped),
    ):
        if show and found:
            print(f"\n  {name}:")
            for s in random.Random(0).sample(found, min(show, len(found))):
                print("   -", " ".join(s.split())[:200])


def research(db: sqlite3.Connection) -> None:
    runs = db.execute(
        "SELECT market_id, COALESCE(event_id, market_id), created_at FROM research_reports"
        " WHERE shadow = 0 AND COALESCE(purpose, '') != 'held_refresh' ORDER BY created_at, id"
    ).fetchall()
    opened: dict[str, int] = {}
    entered = Counter[int]()
    for event, at in db.execute(
        "SELECT COALESCE(event_id, market_id), created_at FROM orders WHERE mode = 'paper'"
        " AND action = 'buy' AND source = 'runtime' AND filled_shares > 0 ORDER BY created_at"
    ):
        if event not in opened:
            opened[event] = at
            entered[at // DAY] += 1
    print("\nResearch of the scan, by UTC day")
    markets: set[str] = set()
    events: set[str] = set()
    earlier: set[str] = set()  # events researched on an earlier day
    for day in sorted({r[2] // DAY for r in runs}):
        c = Counter[str]()
        for market, event, at in (r for r in runs if r[2] // DAY == day):
            c["runs"] += 1
            c["market"] += market not in markets
            c["event"] += event not in events
            c["again"] += event in earlier
            c["entered"] += opened.get(event, at) < at
            markets.add(market)
            events.add(event)
        earlier |= events
        print(
            f"  {c['runs']:3d} runs: {c['market']} on a market never researched before,"
            f" {c['event']} on such an event, {c['again']} on an event of an earlier day, {c['entered']} on an event already entered;"
            f" {entered[day]} new events entered"
        )
    for name, times in (
        ("research", [r[2] for r in runs]),
        ("first entries", list(opened.values())),
    ):
        hours = Counter(t % DAY // 3600 for t in times)
        line = " ".join(f"{h:02d}h:{hours[h]}" for h in sorted(hours))
        print(f"  {name} by UTC hour: {line or 'none'}")


def main(argv: list[str]) -> None:
    show = 0
    if "--show" in argv:
        i = argv.index("--show")
        show = int(argv[i + 1])
        argv = argv[:i] + argv[i + 2 :]
    path = Path(argv[0]) if argv else app_path("polymarket-bot.db")
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    search_text(db, show)
    research(db)


if __name__ == "__main__":
    main(sys.argv[1:])
