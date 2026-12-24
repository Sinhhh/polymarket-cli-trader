"""Every numeric setting has a valid range (review 3.5): `config set` refuses a
value outside it, and a stored value outside it (a hand edit) is a config
problem that refuses BUYs, like a wrong type. Pairs that must agree are
checked together."""

from __future__ import annotations

import json
from typing import Any

import pytest

from pmbot.db import create_db
from pmbot.risk.mandate import check_mandate
from pmbot.utils import bot_config
from pmbot.utils.bot_config import (
    DEFAULT_SETTINGS,
    SETTING_RANGES,
    coerce_setting,
    config_problem,
    reset_bot_config_cache,
)


@pytest.mark.parametrize(
    ("key", "raw"),
    [
        ("risk.max_position_pct", "1.5"),  # the review's table
        ("risk.max_drawdown", "10"),
        ("risk.max_edge", "2.0"),
        ("risk.min_market_prob", "-0.2"),
        ("mandate.max_daily_loss", "-50"),
        ("mandate.max_total_exposure", "-1"),
        ("research.daily_limit", "-5"),
        ("research.daily_limit", "2.5"),  # a count
        ("risk.max_positions", "-1"),
        ("risk.max_positions", "1.5"),
        ("risk.max_market_prob", "1.2"),
        ("risk.liquidity_haircut", "0"),
        ("alerts.min_edge", "1.5"),
        ("paper.bankroll", "0"),
        ("orders.max_sync_age_seconds", "0"),
    ],
)
def test_config_set_refuses_out_of_range_values(key: str, raw: str) -> None:
    with pytest.raises(ValueError, match=key):
        coerce_setting(key, raw)


@pytest.mark.parametrize(
    ("key", "raw", "value"),
    [
        ("risk.max_drawdown", "0.15", 0.15),
        ("risk.max_drawdown", "1", 1),
        ("research.daily_limit", "0", 0),  # no research at all is a valid choice
        ("history.book_levels", "0", 0),
        ("risk.min_edge_threshold", "0", 0),
        ("mandate.max_daily_loss", "25", 25),
    ],
)
def test_in_range_values_are_accepted(key: str, raw: str, value: Any) -> None:
    assert coerce_setting(key, raw) == value


def test_every_numeric_setting_has_a_range_and_its_default_is_in_it() -> None:
    numeric = {
        k
        for k, d in DEFAULT_SETTINGS.items()
        if isinstance(d, int | float) and not isinstance(d, bool)
    }
    assert numeric == set(SETTING_RANGES)
    for k in numeric:
        coerce_setting(k, str(DEFAULT_SETTINGS[k]))  # does not raise


def test_min_and_max_market_prob_must_stay_apart() -> None:
    with pytest.raises(ValueError, match="max_market_prob"):
        coerce_setting("risk.min_market_prob", "0.98")  # default max 0.97
    with pytest.raises(ValueError, match="min_market_prob"):
        coerce_setting("risk.max_market_prob", "0.02")  # default min 0.03


def test_the_uncertain_kelly_multiplier_is_not_above_the_base_one() -> None:
    with pytest.raises(ValueError, match="kelly_multiplier"):
        coerce_setting("risk.kelly_multiplier_uncertain", "0.8")  # base 0.5


def _store(**kv: Any) -> None:
    path = bot_config._config_file()
    data = json.loads(path.read_text("utf-8"))
    data.update(kv)
    path.write_text(json.dumps(data), "utf-8")
    reset_bot_config_cache()


def test_a_stored_out_of_range_value_blocks_buys() -> None:
    _store(**{"risk.max_drawdown": 10})
    assert "risk.max_drawdown" in (config_problem() or "")
    assert not check_mandate(
        create_db(":memory:"), action="buy", shares=1, price=0.5, paper=True
    ).allowed


def test_a_stored_inconsistent_pair_blocks_buys() -> None:
    _store(**{"risk.min_market_prob": 0.9, "risk.max_market_prob": 0.5})
    assert "min_market_prob" in (config_problem() or "")
