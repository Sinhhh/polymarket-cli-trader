"""Cut the crowd's price out of a search result's title and text.

The researcher is never told the market's price, but one news page in five states
one. A forecast that reads it is no longer independent of the market. This is the
rule for what goes in; `anchoring.py` has another for what comes out (the model's
answer), which changes sizes and stays as it is. That one reads "market consensus"
or "bookmaker" as price talk by itself, which here would cut economic news.

It lowers the leak and does not end it: "traders see a 62% chance", a price in words
("heavy favourites") and bare percentages in a table stay. Polls and expert forecasts
stay on purpose. Every pattern here is part of `search_hash`."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .anchoring import _PRICE_CUE, _SENTENCE, _URL, _VENUES_RX

READ_CHARS = 1200  # characters of a result the model is given (prompt.evidence_block)
# A page about prices: this many sentences cut, or PAGE_SOME that are PAGE_SHARE of all.
PAGE_MANY = 5
PAGE_SOME = 3
PAGE_SHARE = 0.25

_I = re.IGNORECASE
# "odds" of a bet, not "against the odds" or "at odds with".
_ODDS_WORD = r"(?:(?<!against the )(?<!against all )(?<!\bat )\bodds\b|\bat odds of\b)"
_ODDS = re.compile(_ODDS_WORD, _I)
# Makes a figure anywhere in the text suspect.
_BET = re.compile(
    rf"{_ODDS_WORD}|"
    r"\b(?:oddsmakers?|favou?rites?|underdogs?|money ?lines?|sports ?books?"
    r"|bookmakers?|bookies?|betting|point spread|over/under)\b",
    _I,
)
# Common in news ("economists favored a cut"), so it counts only for its own sentence.
_FAVORED = re.compile(r"\bfavou?red\b", _I)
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
    r"\b(?:bookmakers?|bookies?|oddsmakers?|sports ?books?|betting markets?"
    r"|market (?:consensus|pricing|implies|implied))\b",
    _I,
)
_PAYS = re.compile(r"\b(?:pays|ask|bid)\b", _I)  # "$100 on Polymarket at the ask pays"
# A market's side with its price. A referendum poll reads the same, so it counts only
# on a page that names a venue or states another price, and not beside a poll.
_SIDE = re.compile(
    r"\b(?:yes|no)\s+(?:is |was |trades |trading |priced )?at\s+\d+(?:\.\d+)?\s*(?:%|percent|cents)",
    _I,
)
_CHANCE = re.compile(
    r"\d(?:\.\d+)?\s*(?:%|percent)\s+(?:\w+\s+)?(?:chance|probability|likelihood|odds)"
    r"|(?:chance|probability|likelihood|odds)\s+(?:of|at|is|was)\s+(?:\w+\s+)?\d+(?:\.\d+)?\s*(?:%|percent)"
    r"|\d\s*¢",
    _I,
)
_SIGN = "[+\\-\u2212\u2013]"
# +150, not "+250 jobs", "2026-2027" or "-150.5"
_AMERICAN = re.compile(
    rf"(?<![\w.,/]){_SIGN}\d{{3,5}}(?![\w%]|[.,]\d)"
    r"(?!\s+(?!favou?rites?|underdogs?|odds|vs|at|on|and|to win)[a-z])"
)
# "3-point favorites", "5/1 to win", "favourites at 2.40"; not "2/3 of"
_FIGURE = re.compile(
    r"\b\d{1,2}(?:\.5)?[- ]points? (?:favou?rites?|underdogs?)"
    r"|\b\d{1,3}/\d{1,2}\s+(?:to win|favou?rites?|underdogs?|odds)"
    r"|\b(?:odds|favou?rites?|favou?red|underdogs?|priced)\s+(?:(?:of|at|are|is)\s+)*"
    r"(?:\d{1,3}/\d{1,2}|\d{1,2}\.\d{2})\b(?!\s*%)",
    _I,
)
_SPREAD = re.compile(
    rf"(?<![\w.]){_SIGN}\d{{1,2}}\.5(?![\w%])"
    r"|\b(?:over/under|o/u|point total)\b[\s:(]*(?:(?:is|was|of|at|now|set)\s+)*\d",
    _I,
)
# "favored by 6.5 points", but not a lead in the polls, which is evidence.
_FAVORED_BY = re.compile(r"\bfavou?red by (?:about )?\d{1,2}(?:\.5)? points?\b", _I)
_POLL = re.compile(r"\b(?:polls?|polling|survey|surveys)\b", _I)
# "Odds: Arsenal 2.40, Draw 3.30": the word and at least two of these, not an amount of
# money or a percentage.
_PRICE = re.compile(
    r"(?<![\w.,/$\u20ac\u00a3])(?:\d{1,3}/\d{1,2}|\d{1,2}\.\d{2})(?![\w/]|[.,]\d)"
    r"(?!\s*(?:%|percent|million|billion))"
)
# A cell of an odds table: a line that holds nothing but a figure. No percentages:
# a bare "30%" was part of a market's own rules.
_CELL = re.compile(
    rf"\W*(?:{_SIGN}\d{{3,5}}|{_SIGN}\d{{1,2}}(?:\.5)?|[ou]?\s*\d{{1,3}}\.5|\d{{1,2}}\.\d{{2}}"
    r"|\d{1,3}/\d{1,2}|\d+(?:\.\d+)?\s*¢)\W*",
    _I,
)


@dataclass(frozen=True)
class CutText:
    text: str  # what is left, as it came
    cut: int  # sentences cut from the part the model would have read
    drop: bool  # nothing left, or a page about prices: leave the result out


def _priced(sentence: str, betting: bool, pair: bool, market: bool) -> bool:
    t = _URL.sub(" ", sentence)
    betting = betting or _FAVORED.search(t) is not None
    if any(rx.search(t) for _, rx in _VENUES_RX) and (
        _PRICE_CUE.search(t) or _PAYS.search(t)
    ):
        return True
    if _ODDS_WORDS.search(t):
        return True
    if market and _SIDE.search(t) and not _POLL.search(t):
        return True
    odds = _FIGURE.search(t) or (_AMERICAN.search(t) and (betting or pair))
    if odds or (_MAYBE.search(t) and _CHANCE.search(t)):
        return True
    if betting and _SPREAD.search(t):
        return True
    if _FAVORED_BY.search(t) and not _POLL.search(t):
        return True
    if _ODDS.search(t) and len(_PRICE.findall(t)) >= 2:
        return True
    return (betting or pair) and _CELL.fullmatch(t) is not None


def cut_prices(text: str) -> CutText:
    """The text without the sentences that state a crowd price. Betting words, venues
    and pairs of American odds are looked for in the whole text, because tables and
    "vs." split into sentences that look harmless one by one."""
    whole = _URL.sub(" ", text)
    betting = _BET.search(whole) is not None
    pair = len(_AMERICAN.findall(whole)) >= 2
    market = any(rx.search(whole) for _, rx in _VENUES_RX) or any(
        _priced(s, betting, pair, False) for s in _SENTENCE.split(text)
    )
    kept: list[str] = []
    size = read = cut = 0
    gone = False
    start = 0
    ends = [m.end() for m in _SENTENCE.finditer(text)]
    for end in [*ends, len(text)]:
        piece, start = text[start:end], end  # with the break that ends it
        in_view = size < READ_CHARS
        if piece.strip() and _priced(piece, betting, pair, market):
            gone = True
            cut += in_view
            continue
        kept.append(piece)
        size += len(piece)
        read += in_view and bool(piece.strip())
    if not gone:
        return CutText(text, 0, False)
    left = "".join(kept).strip()
    page = cut >= PAGE_MANY or (cut >= PAGE_SOME and cut >= PAGE_SHARE * (cut + read))
    return CutText(left, cut, page or not left)


def states_price(title: str) -> bool:
    return cut_prices(title).cut > 0
