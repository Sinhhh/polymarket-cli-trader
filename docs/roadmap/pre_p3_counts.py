"""Counts for pre-p3-changes.md, from pmbot's own database. Opens it read-only and prints
counts only: no price paid, no return, no P&L, no market name.

    python pre_p3_counts.py [path of polymarket-bot.db]

Run it with the Python that has pmbot installed.
"""

from __future__ import annotations

import sqlite3
import sys
from collections import Counter
from pathlib import Path

from pmbot.research.anchoring import _SENTENCE, quotes_market_price
from pmbot.utils.paths import app_path

SEEN = 1200  # characters of a result the model is given (prompt.evidence_block)


def share(n: int, of: int) -> str:
    return f"{n} of {of}" + (f" ({n / of:.0%})" if of else "")


def main(path: Path) -> None:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    rows = db.execute(
        "SELECT e.report_id, e.snippet FROM research_evidence e"
        " JOIN research_reports r ON r.id = e.report_id WHERE e.snippet IS NOT NULL"
    ).fetchall()
    per_report: Counter[int] = Counter()
    hit_reports: set[int] = set()
    hits = sentences = priced = emptied = 0
    for report, text in rows:
        parts = [s for s in _SENTENCE.split(text[:SEEN]) if s.strip()]
        bad = sum(quotes_market_price(s) for s in parts)
        per_report[report] += 1
        sentences += len(parts)
        priced += bad
        if bad:
            hits += 1
            hit_reports.add(report)
            emptied += bad == len(parts)
    print("Search results the model read")
    print(f"  with a crowd price in the text: {share(hits, len(rows))}")
    print(f"  sentences with one:             {share(priced, sentences)}")
    print(f"  nothing left without them:      {share(emptied, len(rows))}")
    print(
        f"  reports with at least one:      {share(len(hit_reports), len(per_report))}"
    )

    runs = db.execute(
        "SELECT market_id, COALESCE(event_id, market_id), created_at FROM research_reports"
        " WHERE shadow = 0 AND COALESCE(purpose, '') != 'held_refresh'"
    ).fetchall()
    print("\nResearch of the scan")
    print(
        f"  {len(runs)} runs, {len({r[0] for r in runs})} markets, {len({r[1] for r in runs})} events,"
        f" {len({r[2] // 86400 for r in runs})} UTC days"
    )
    buys = db.execute(
        "SELECT o.created_at FROM orders o WHERE o.mode = 'paper' AND o.action = 'buy'"
        " AND o.source = 'runtime' AND o.filled_shares > 0"
    ).fetchall()
    for name, times in (
        ("research", [r[2] for r in runs]),
        ("entries", [b[0] for b in buys]),
    ):
        hours = Counter(t % 86400 // 3600 for t in times)
        line = " ".join(f"{h:02d}h:{hours[h]}" for h in sorted(hours))
        print(f"  {name} by UTC hour: {line or 'none'}")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else app_path("polymarket-bot.db"))
