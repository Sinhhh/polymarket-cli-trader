"""What a market is about, from Polymarket's tags (strategy v4.1).

Polymarket gives no category field any more, and returns tags only when asked for
them (`include_tag`). A market has several, in no useful order: "Venezuela",
"Geopolitics", "Cuba". Here they become one broad category, for the limit per
category, and the answer to whether the market asks for a crypto price.

Only whole tags count, by label or slug. No word is searched for inside one."""

from __future__ import annotations

from typing import Any

OTHER = "Other"  # no tag, or none of the ones below. Limited like any category.

# A market with tags of several categories gets the first of them. The narrow and
# certain ones come first; those that Polymarket adds to almost anything, last.
CATEGORIES: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "Sports",
        frozenset(
            {"sports", "esports", "nfl", "nba", "mlb", "nhl", "soccer", "football"}
        ),
    ),
    ("Crypto", frozenset({"crypto", "crypto prices"})),
    ("Economy", frozenset({"economy"})),
    ("Finance", frozenset({"finance", "business"})),
    ("Geopolitics", frozenset({"geopolitics"})),
    ("Politics", frozenset({"politics", "elections"})),
    ("Tech", frozenset({"tech", "ai"})),
    ("Science", frozenset({"science"})),
    ("Weather", frozenset({"weather"})),
    ("Culture", frozenset({"culture"})),
    ("World", frozenset({"world"})),
)

CRYPTO_PRICES = "crypto prices"
# Tags of the crypto price series. Together with "Crypto" they give such a market
# away when Polymarket drops or renames the tag above.
_PRICE_SERIES = frozenset(
    {
        "hit price",
        "up or down",
        "multi strikes",
        "recurring",
        "price milestone",
        "price comparison",
    }
)


def _names(tag: Any) -> set[str]:
    """A tag's label and slug, in one spelling: "Crypto Prices", "crypto-prices"."""
    out = set()
    for key in ("label", "slug"):
        v = tag.get(key) if isinstance(tag, dict) else getattr(tag, key, None)
        if isinstance(v, str) and v.strip():
            out.add(" ".join(v.lower().replace("-", " ").split()))
    return out


def _read(tags: Any) -> list[set[str]]:
    return [_names(t) for t in tags] if isinstance(tags, list | tuple) else []


def category_of(tags: Any) -> str:
    names = set().union(*_read(tags))
    return next((name for name, known in CATEGORIES if names & known), OTHER)


def asks_crypto_price(tags: Any) -> bool | None:
    """Whether the market asks where a coin's price will be: pmbot does not see that
    price, so it has no forecast to offer. None: the tags do not say (there are none,
    or one cannot be read), which allows no automatic BUY either."""
    read = _read(tags)
    names = set().union(*read)
    if CRYPTO_PRICES in names or ("crypto" in names and names & _PRICE_SERIES):
        return True
    return False if read and all(read) else None


def no_entry_reason(asks_price: bool | None) -> str | None:
    """Why the strategy does not enter a market, whatever its edge."""
    if asks_price is None:
        return (
            "no usable tags: Polymarket did not say whether it asks for a crypto price"
        )
    return (
        "it asks for a crypto price, which pmbot does not see" if asks_price else None
    )
