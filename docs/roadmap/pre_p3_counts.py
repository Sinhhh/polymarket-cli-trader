"""Counts for pre-p3-changes.md, from pmbot's own database. Opens it read-only and prints
counts only: no price paid, no return, no P&L.

    python pre_p3_counts.py [path of polymarket-bot.db] [--show N]

--show N also prints, so that a person can judge them: N of the sentences the draft rule
would cut, N that only the old rule would, and N sentences left in results with several
cuts. All of it is public text. Run it with the Python that has pmbot installed.

`cut` is the draft of the rule in §3. Nothing in pmbot uses it.
"""

from __future__ import annotations

import random
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from pmbot.research.anchoring import (
    _PRICE_CUE,
    _SENTENCE,
    _URL,
    _VENUES_RX,
    quotes_market_price,
)
from pmbot.utils.paths import app_path

HEAVY = 3  # cuts from which on a result may be a page about prices
SEEN = 1200  # characters of a result the model is given (prompt.evidence_block)
DAY = 86_400

_I = re.IGNORECASE
_BET = re.compile(
    r"\b(?:odds|favou?rites?|underdogs?|money ?lines?|sports ?books?|bookmakers?|bookies?"
    r"|betting|point spread|over/under)\b",
    _I,
)
# Always about a price.
_ODDS_WORDS = re.compile(
    r"\b(?:betting[- ]odds|money ?lines?|market odds|oddschecker"
    r"|implied (?:probability|probabilities|odds|chance)"
    r"|(?:decimal|fractional|american) odds"
    r"|market consensus (?:now|over time|price)"
    r"|market (?:pricing|implies)\b.{0,40}\b(?:chance|probability|likelihood|odds))\b",
    _I,
)
# About a price only with a figure of one: also said of forecasts, companies and rates.
_MAYBE = re.compile(
    r"\b(?:bookmakers?|bookies?|sports ?books?|betting markets?"
    r"|market (?:consensus|pricing|implies|implied))\b",
    _I,
)
_PAYS = re.compile(r"\b(?:pays|ask|bid)\b", _I)  # "$100 on Polymarket at the ask pays"
_CHANCE = re.compile(
    r"\d(?:\.\d+)?\s*(?:%|percent)\s+(?:\w+\s+)?(?:chance|probability|likelihood|odds)"
    r"|(?:chance|probability|likelihood|odds)\s+(?:of|at|is|was)\s+(?:\w+\s+)?\d+(?:\.\d+)?\s*(?:%|percent)"
    r"|\d\s*¢",
    _I,
)
_SIGN = "[+\\-\u2212\u2013]"
# +150, not "+250 jobs", "2026-2027" or "-150.5"
_AMERICAN = re.compile(
    rf"(?<![\w.,/]){_SIGN}\d{{3,5}}(?![\w%]|[.,]\d)(?!\s+(?!favou?rites?|underdogs?|odds|vs|at|on|and|to win)[a-z])"
)
_FIGURE = re.compile(  # "5/1 to win", "favourites at 2.40", "3-point favorites"; not "2/3 of"
    r"\b\d{1,2}(?:\.5)?[- ]points? (?:favou?rites?|underdogs?)|\b\d{1,3}/\d{1,2}\s+(?:to win|favou?rites?|underdogs?|odds)"
    r"|\b(?:odds|favou?rites?|underdogs?|priced)\s+(?:(?:of|at|are|is)\s+)*(?:\d{1,3}/\d{1,2}|\d{1,2}\.\d{2})\b(?!\s*%)",
    _I,
)
_SPREAD = re.compile(
    rf"(?<![\w.]){_SIGN}\d{{1,2}}\.5(?![\w%])|\b(?:over/under|o/u)\s+(?:of\s+)?\d", _I
)
# A cell of an odds table: a line that holds nothing but a figure.
_CELL = re.compile(
    rf"\W*(?:{_SIGN}\d{{3,5}}|{_SIGN}\d{{1,2}}(?:\.5)?|[ou]?\s*\d{{1,3}}\.5|\d{{1,2}}\.\d{{2}}|\d{{1,3}}/\d{{1,2}}|\d+(?:\.\d+)?\s*¢)\W*",
    _I,
)


def cut(text: str) -> tuple[list[str], list[tuple[str, str]]]:
    """(sentences kept, (rule, sentence) cut) of one result's text."""
    clean = _URL.sub(" ", text)
    betting = bool(_BET.search(clean))
    pair = len(_AMERICAN.findall(clean)) >= 2
    keep, out = [], []
    for s in _SENTENCE.split(text):
        if not s.strip():
            continue
        t = _URL.sub(" ", s)
        priced = _FIGURE.search(t) or (_AMERICAN.search(t) and (betting or pair))
        if any(rx.search(t) for _, rx in _VENUES_RX) and (
            _PRICE_CUE.search(t) or _PAYS.search(t)
        ):
            why = "venue"
        elif _ODDS_WORDS.search(t):
            why = "odds words"
        elif _MAYBE.search(t) and (priced or _CHANCE.search(t)):
            why = "market with a figure"
        elif priced or (betting and _SPREAD.search(t)):
            why = "bare odds"
        elif (betting or pair) and _CELL.fullmatch(t):
            why = "odds table"
        else:
            keep.append(s)
            continue
        out.append((why, s))
    return keep, out


def price_page(kept: int, gone: int) -> bool:
    """A page that is about prices, not a report that mentions one: dropped whole."""
    return gone >= 5 or (gone >= 3 and gone >= 0.25 * (kept + gone))


def share(n: int, of: int) -> str:
    return f"{n} of {of}" + (f" ({n / of:.0%})" if of else "")


def search_text(db: sqlite3.Connection, show: int) -> None:
    rows = db.execute(
        "SELECT report_id, title, snippet, url FROM research_evidence WHERE snippet IS NOT NULL"
    ).fetchall()
    n = Counter[str]()
    rules = Counter[str]()
    reports: set[int] = set()
    new: list[str] = []
    old_only: list[str] = []
    sizes: list[tuple[int, int]] = []  # (cut, all) of each result with a cut
    left: list[str] = []
    sites = Counter[str]()
    for report, title, text, url in rows:
        keep, out = cut(text[:SEEN])
        if out:
            sizes.append((len(out), len(out) + len(keep)))
            sites[urlsplit(url).hostname or "?"] += 1
            if price_page(len(keep), len(out)):
                n["page"] += 1
            elif len(out) >= HEAVY:
                left += keep
        old = [s for s in _SENTENCE.split(text[:SEEN]) if quotes_market_price(s)]
        kept = set(keep)
        n["sentences"] += len(keep) + len(out)
        n["cut"] += len(out)
        n["with"] += bool(out)
        n["empty"] += not keep
        n["title"] += bool(cut(title or "")[1])
        n["old"] += len(old)
        old_only += [s for s in old if s in kept]
        rules.update(why for why, _ in out)
        new += [f"[{why}] {s}" for why, s in out]
        if out:
            reports.add(report)
    print("Search results the model read, under the draft rule")
    print(f"  with a crowd price in the text: {share(n['with'], len(rows))}")
    print(f"  sentences cut:                  {share(n['cut'], n['sentences'])}")
    print(f"  nothing left:                   {share(n['empty'], len(rows))}")
    print(
        f"  reports with at least one:      {share(len(reports), len({r[0] for r in rows}))}"
    )
    print(f"  with a price in the title:      {share(n['title'], len(rows))}")
    print(f"  by rule: {dict(rules.most_common()) or 'none'}")
    print(
        f"  today's title rule on the text: {n['old']} sentences, {len(old_only)} of them not cut by the draft"
    )
    print(f"  pages about prices, dropped:    {share(n['page'], len(rows))}")
    for least in (1, 2, HEAVY, 5, 10):
        print(f"  results with {least}+ cuts: {sum(c >= least for c, _ in sizes)}")
    for part in (0.1, 0.25, 0.5):
        print(
            f"  results that lose {part:.0%} or more: {sum(c >= part * n for c, n in sizes)}"
        )
    print(f"  sites with cuts: {dict(sites.most_common(15))}")
    for name, found in (
        ("cut by the draft", new),
        ("cut only by today's rule", old_only),
        (f"left in results with {HEAVY}+ cuts that are not dropped", left),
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
