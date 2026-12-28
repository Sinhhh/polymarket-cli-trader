"""The crowd's price is cut from search results before the researcher reads them
(docs/roadmap/pre-p3-changes.md §3)."""

# ruff: noqa: F811 — pytest fixtures
from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from pmbot.db import create_db
from pmbot.history import store, versions
from pmbot.research import anchoring, crowd_text, store_research
from pmbot.research.crowd_text import cut_prices, states_price
from pmbot.research.prompt import evidence_block
from pmbot.utils.bot_config import set_bot_setting
from test_evidence_rows import rows
from test_tavily_search import SUBJECT, answer, claude, key  # noqa: F401

PRICED = [
    "Kalshi has it at 18%.",
    "$100 on Polymarket at the ask pays $2,325",
    "Polymarket0.10¢Polymarket US1¢",
    "Betting odds favour Arsenal.",
    "| Moneyline | 1.66 | 2.26 |",
    "Market pricing implies an 80% chance of a cut.",
    "Market pricing puts the chance of a US announcement by December 31st at a low level.",
    "Market consensus now: December 22, 2026 97%, December 25, 2026 90%.",
    "## Market consensus over time",
    "Bookmakers give Arsenal a 62% chance of the title.",
    "The bookmaker has Arsenal at 5/1 odds.",
    "Lakers -150, Celtics +130",
    "Lakers -150 vs. Celtics +130",
    "Lakers \u2212150 favorites over Celtics",
    "Lakers | -150 | Celtics | +130",
    "| bet365 | -235 | +190 |",
    "Panthers: -126\nSteelers: +106",
    "Lakers\n-150\nCeltics\n+130",
    "- Jaguars -3.5 (-112)\nmoneyline",
    "Arsenal are 5/1 to win.",
    "Arsenal are favourites at 2.40.",
    "The San Francisco 49ers are 3-point favorites over the Kansas City Chiefs.",
    "Lakers (-6.5) host Celtics, over/under 221.5",
    "The Lakers are favored by 6.5 points",
    "Arsenal are favoured at 1.65.",
    "Oddsmakers have the Lakers at -150.",
    "The Lakers (-150) are favored.",
    "The Lakers (-6.5) are favored.",
    "The Lakers won at odds of -150.",
    "Odds: Arsenal 2.40, Draw 3.30, Chelsea 2.90.",
    "Best odds: Arsenal 6/5, draw 5/2, Chelsea 21/10.",
    "The over/under is 221.5",
    "Over/under: 221.5",
    "The over/under was set at 44.5.",
    "The favorites play a game with a point total of 227.5.",
]
PLAIN = [
    "GDP growth of 2.1% beat the market consensus of 1.8%.",
    "The euro fell despite market pricing of a hike.",
    "The bookmaker Betway sponsors the club.",
    "US CPI tops market consensus",
    "Euro slips as market pricing shifts",
    "Model projection, not a bookmaker price.",
    "Bookmakers paid 15% more tax.",
    "The Polymarket CEO spoke.",
    "They need 2/3 of the votes to win.",
    "Payrolls rose +250 jobs.",
    "Sales changed -1200 units and +300 units.",
    "Arsenal won 3-1.",
    "In the 2026/27 season they are favourites.",
    "Favourites Arsenal won 62% of their games.",
    "Against the odds, he raised 2.40 million.",
    "McIlroy (-6) leads.",
    "GDP fell (-1.5) then (-0.5).",
    "The vote is on 12/28.",
    "A poll gives Smith 62%.",
    "Smith is favored to win the seat.",
    "Economists favored a cut. GDP fell (-1.5) in May.",
    "Voters favored the plan\n2.40\n-1.5\n52.5",
    "Against the odds, it passed. GDP fell (-1.5) in May.",
    "Against all odds, it passed. GDP fell (-1.5) in May.",
    "The two sides are at odds. GDP fell (-1.5) in May.",
    "A poll has Smith favored by 5 points.",
    "Smith is favored by 5 points in the latest polls.",
    "Oddsmakers in Nevada pay 6.75% tax.",
    "Against the odds, the share rose from 2.40 to 3.10.",
    "The two sides are at odds over fees of 2.40 and 3.10.",
    "The odds fell as petrol went from $2.40 to $3.10.",
    "Odds improved as rates went from 2.40% to 3.10%.",
    "Our favourite: the market resolves to the lowest bracket (<\n30%).",
]


@pytest.mark.parametrize("text", PRICED)
def test_a_sentence_that_states_a_price_is_cut(text: str) -> None:
    assert states_price(text) and cut_prices(text).cut >= 1


def test_the_price_of_yes_or_no_is_cut_when_the_page_names_a_market() -> None:
    price = "Ceasefire continues through January 31, 2027: Yes is at 80.5%."
    assert cut_prices(f"Polymarket's rules are long. {price}").cut == 1
    assert cut_prices("Polymarket's rules are long. No trades at 19%.").cut == 1
    # A referendum poll: evidence, no market anywhere on the page.
    assert cut_prices("In the latest poll Yes is at 52%.").cut == 0


@pytest.mark.parametrize("text", PLAIN)
def test_a_sentence_that_states_none_stays(text: str) -> None:
    assert not states_price(text)
    c = cut_prices(text)
    assert (c.text, c.cut, c.drop) == (text, 0, False)


def test_no_part_of_a_betting_line_is_left() -> None:
    news = "Smith is out of the match. " * 9
    c = cut_prices(news + "Celtics -6.5; over/under is 221.5")
    assert c.cut == 2 and c.text == news.strip()


def test_the_price_of_yes_is_cut_on_a_page_that_states_another_price() -> None:
    # Seen on the server: the page named no venue.
    price = (
        "Israel x Iran ceasefire continues through…: January 31, 2027 Yes is at 80.5%."
    )
    c = cut_prices(f"These prices are bets. {price}\n## Market consensus over time")
    assert c.cut == 2 and "80.5" not in c.text
    poll = "Betting odds favour Yes. In the latest poll Yes is at 52%."
    assert cut_prices(poll).text == "In the latest poll Yes is at 52%."


def test_only_the_sentence_goes_and_the_rest_is_as_it_came() -> None:
    c = cut_prices(
        "Smith is out.  Kalshi has it at 18%. The vote is\n\nTuesday; or so."
    )
    assert c.text == "Smith is out.  The vote is\n\nTuesday; or so."
    assert (c.cut, c.drop) == (1, False)


NEWS = "Smith is out of the match. "


@pytest.mark.parametrize(
    "news, prices, drop",
    [(1, 1, False), (1, 2, False), (9, 3, True), (10, 3, False), (30, 5, True)],
)
def test_a_page_about_prices_is_dropped(news: int, prices: int, drop: bool) -> None:
    text = "Kalshi has it at 18%. " * prices + NEWS * news
    assert cut_prices(text).drop is drop


def test_a_text_with_nothing_left_is_dropped() -> None:
    assert cut_prices("Kalshi has it at 18%.").drop
    assert not cut_prices("").drop  # nothing was cut: as today


def test_a_page_is_judged_by_the_part_the_model_reads() -> None:
    text = NEWS * 60 + "Kalshi has it at 18%. " * 6  # the prices come after 1,200
    c = cut_prices(text)
    assert not c.drop and c.cut == 0 and "Kalshi" not in c.text


def serve(monkeypatch: pytest.MonkeyPatch, *results: dict[str, Any]) -> None:
    def post(url: str, json: Any, **kw: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(200, json={"results": list(results)}, request=request)

    monkeypatch.setattr(httpx, "post", post)


def hit(n: int, content: str, title: str = "News") -> dict[str, Any]:
    return {"url": f"https://a.example/{n}", "title": title, "content": content}


def test_the_cut_comes_before_the_1200_characters_and_is_what_is_stored(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(
        monkeypatch,
        hit(1, "Kalshi has it at 18%. " + "x" * 1199 + "Z and more"),
        hit(2, "Kalshi has it at 18%."),
        hit(3, "text", "Lakers -150 favorites over Celtics"),
        hit(4, "Fine.", "US CPI tops market consensus"),
        {"url": "https://kalshi.com/x", "title": "Kalshi 18%", "content": "Odds."},
    )
    set_bot_setting("research.search", "tavily")
    p, sent = claude(answer())
    out = p.research(SUBJECT)
    prompt = sent[0]["messages"][0]["content"]
    assert "x" * 1199 + "Z\n" in prompt and "Kalshi" not in prompt
    assert "example/2" not in prompt and "example/3" not in prompt
    assert "US CPI tops market consensus" in prompt
    assert out.search_cuts == {"sentences": 1, "pages": 2, "sites": 1}

    db = create_db(":memory:")
    from conftest import make_market

    report = store_research(db, make_market(), p, out, 0.5)
    stored = rows(db, report.id)
    assert [r["url"][-1] for r in stored] == ["1", "4"]
    assert stored[0]["snippet"][:1200] in prompt
    raw = db.execute("SELECT raw_json FROM research_reports").fetchone()[0]
    assert json.loads(raw)["search_cuts"] == {"sentences": 1, "pages": 2, "sites": 1}
    (event,) = store.events(db, store.FORECAST)
    assert event["payload"]["evidence"]["search_cuts"] == out.search_cuts


def test_with_every_result_dropped_research_goes_on_without_any(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(monkeypatch, hit(1, "Kalshi has it at 18%."))
    set_bot_setting("research.search", "tavily")
    p, sent = claude(answer())
    out = p.research(SUBJECT)
    assert evidence_block([]) in sent[0]["messages"][0]["content"]
    assert out.evidence_mode == "none" and out.evidence_grade == "C"


def test_the_model_cannot_set_the_cuts(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    p, _ = claude(answer(search_cuts={"sentences": 9}))
    assert p.research(SUBJECT).search_cuts is None  # Claude's own search: not read


PATTERNS = [n for n, v in vars(crowd_text).items() if isinstance(v, re.Pattern)]


@pytest.mark.parametrize("name", [*PATTERNS, "READ_CHARS"])
def test_a_changed_pattern_changes_the_search_hash(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert {"_SENTENCE", "_URL", "_PRICE_CUE"} <= set(PATTERNS)
    versions.search_hash.cache_clear()
    before = versions.search_hash()
    changed: Any = 7 if name == "READ_CHARS" else re.compile("other")
    monkeypatch.setattr(crowd_text, name, changed)
    versions.search_hash.cache_clear()
    assert versions.search_hash() != before
    versions.search_hash.cache_clear()


def test_a_changed_venue_changes_the_search_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    versions.search_hash.cache_clear()
    before = versions.search_hash()
    monkeypatch.setattr(anchoring, "_VENUES", [("X", "x")])
    versions.search_hash.cache_clear()
    assert versions.search_hash() != before
    versions.search_hash.cache_clear()
