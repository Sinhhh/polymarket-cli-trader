"""config.json is risk state: a file that cannot be read, or a setting stored
with the wrong type, must refuse new exposure instead of reverting silently to
the defaults (which would release an engaged kill switch)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from pmbot.db import create_db
from pmbot.risk.mandate import check_mandate, engage_kill_switch, mandate_status
from pmbot.utils import bot_config
from pmbot.utils.bot_config import (
    config_problem,
    reset_bot_config_cache,
    set_bot_setting,
)


def buy(db: Any) -> Any:
    return check_mandate(db, action="buy", shares=1, price=0.5, paper=True)


def write_raw(text: str) -> None:
    bot_config._config_file().write_text(text, "utf-8")
    reset_bot_config_cache()


@pytest.fixture
def db() -> Any:
    return create_db(":memory:")


class TestUnreadableConfig:
    def test_a_truncated_file_blocks_buys_and_keeps_the_kill_switch_on(
        self, db: Any
    ) -> None:
        engage_kill_switch()
        write_raw(
            '{"mandate.kill_switch": true, "risk.max_drawdown": 0.1'
        )  # crash mid-write
        assert "cannot be read" in (config_problem() or "")
        d = buy(db)
        assert not d.allowed and "config.json" in d.reason
        assert mandate_status(db)["kill_switch"] is True
        assert check_mandate(db, action="sell", shares=1, price=0.5, paper=True).allowed

    def test_not_an_object(self, db: Any) -> None:
        write_raw("[]")
        assert not buy(db).allowed

    def test_writes_are_refused_rather_than_dropping_the_other_settings(self) -> None:
        write_raw('{"risk.max_drawdown": 0.1,')
        with pytest.raises(ValueError, match="cannot be read"):
            set_bot_setting("mandate.kill_switch", False)
        assert (
            bot_config._config_file().read_text("utf-8") == '{"risk.max_drawdown": 0.1,'
        )

    def test_a_missing_file_is_the_defaults(self, db: Any) -> None:
        bot_config._config_file().unlink()
        reset_bot_config_cache()
        assert config_problem() is None and buy(db).allowed


class TestStoredValues:
    @pytest.mark.parametrize("value", ["ture", "false", 0, None])
    def test_a_kill_switch_that_is_not_a_boolean_counts_as_on(
        self, db: Any, value: Any
    ) -> None:
        data = json.loads(bot_config._config_file().read_text("utf-8"))
        data["mandate.kill_switch"] = value
        write_raw(json.dumps(data))
        assert not buy(db).allowed
        assert mandate_status(db)["kill_switch"] is True

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("risk.max_drawdown", "0.1"),
            ("mandate.max_daily_loss", True),
            ("orders.auto_sync", "yes"),
        ],
    )
    def test_a_wrong_type_blocks_buys(self, db: Any, key: str, value: Any) -> None:
        data = json.loads(bot_config._config_file().read_text("utf-8"))
        data[key] = value
        write_raw(json.dumps(data))
        assert key in (config_problem() or "")
        assert not buy(db).allowed

    def test_unknown_keys_are_ignored(self, db: Any) -> None:
        data = json.loads(bot_config._config_file().read_text("utf-8"))
        data["some.old_setting"] = "x"
        write_raw(json.dumps(data))
        assert config_problem() is None


def test_writes_are_atomic(monkeypatch: pytest.MonkeyPatch) -> None:
    """The new file replaces the old one in one step: a failed write leaves the
    old file whole."""
    set_bot_setting("risk.max_drawdown", 0.1)
    before = bot_config._config_file().read_text("utf-8")

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(bot_config.os, "replace", boom)
    with pytest.raises(OSError):
        set_bot_setting("risk.max_drawdown", 0.15)
    assert bot_config._config_file().read_text("utf-8") == before
    assert not list(
        bot_config._config_file().parent.glob("config.json.*")
    )  # no temp file left
