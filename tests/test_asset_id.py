"""Which of a market's two ids is traded: the CTF token or the V2 position."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from pmbot.polymarket.normalize import normalize_market


@pytest.mark.parametrize(
    "version, token, position, traded",
    [
        ("v1", "tok", None, "tok"),
        # Gamma lists position ids on some V1 markets too; they have no order book.
        ("v1", "tok", "pos", "tok"),
        ("v1", None, "pos", "pos"),
        ("v2", "tok", "pos", "pos"),
        ("v2", "tok", None, "tok"),
        (None, "tok", "pos", "pos"),
    ],
)
def test_the_asset_id_follows_the_protocol_version(
    version: str | None, token: str | None, position: str | None, traded: str
) -> None:
    side = NS(label="Yes", token_id=token, position_id=position, price="0.1")
    m = normalize_market(
        NS(id="1", question="Q", version=version, outcomes=NS(yes=side, no=side))
    )
    assert (m.yes.asset_id, m.no.asset_id) == (traded, traded)
