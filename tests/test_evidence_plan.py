"""autonomy.evidence_plan and the freeze (roadmap v0.11.1 §10, tests 35-36)."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from pmbot.autonomy import evidence as ev
from pmbot.autonomy.epochs import epoch_pnl, sync_epoch
from pmbot.autonomy.status import autonomy_status, render_autonomy
from pmbot.history.versions import STRATEGY_VERSION
from pmbot.utils.bot_config import change_setting, config_problem, set_bot_setting
from test_autonomy import db, home, on, prov  # noqa: F401

PLAN, OTHER = "a" * 64, "b" * 64


@pytest.fixture(autouse=True)
def plans(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two plans this pmbot knows, for the strategy it has."""
    for h in (PLAN, OTHER):
        monkeypatch.setitem(ev.PLANS, h, replace(ev.P3, strategy=STRATEGY_VERSION))


def kinds(db: Any) -> list[str]:  # noqa: F811
    return [e.kind for e in reversed(epoch_pnl(db))]


def text(db: Any) -> str:  # noqa: F811
    s = autonomy_status(db)
    assert s is not None
    return "\n".join(render_autonomy(s))


def test_only_an_epoch_with_a_plan_is_evidence(db: Any) -> None:  # noqa: F811
    on()
    assert sync_epoch(db) == 1
    assert kinds(db) == ["rehearsal"] and "epoch 1 (rehearsal)" in text(db)
    set_bot_setting("autonomy.evidence_plan", PLAN)
    assert sync_epoch(db) == 2 and sync_epoch(db) == 2
    assert kinds(db) == ["rehearsal", "evidence"]
    assert "epoch 2 (evidence)" in text(db) and PLAN[:12] in text(db)
    set_bot_setting("autonomy.evidence_plan", OTHER)
    assert sync_epoch(db) == 3
    ended = db.execute("SELECT end_reason FROM autonomy_epochs WHERE id = 2").fetchone()
    assert ended[0] == "settings changed"
    set_bot_setting("autonomy.evidence_plan", "")
    assert sync_epoch(db) == 4 and kinds(db)[-1] == "rehearsal"


def test_an_epoch_before_v4_is_never_evidence(db: Any) -> None:  # noqa: F811
    assert STRATEGY_VERSION == "v4.1"
    on(autonomy__evidence_plan=PLAN)
    sync_epoch(db)
    row = json.loads(
        db.execute("SELECT settings_json FROM autonomy_epochs").fetchone()[0]
    )
    row["strategy_version"] = "v3.1"
    db.execute("UPDATE autonomy_epochs SET settings_json = ?", (json.dumps(row),))
    assert kinds(db) == ["rehearsal"]
    db.execute("UPDATE autonomy_epochs SET settings_json = 'not json'")
    assert kinds(db) == ["rehearsal"]


@pytest.mark.parametrize("bad", ["yes", "a" * 63, "A" * 64, "plan.md"])
def test_the_plan_is_a_sha256(bad: str) -> None:
    with pytest.raises(ValueError, match="sha256sum"):
        change_setting("autonomy.evidence_plan", bad)
    set_bot_setting("autonomy.evidence_plan", bad)
    assert "autonomy.evidence_plan" in (config_problem() or "")
    set_bot_setting("autonomy.evidence_plan", PLAN)
    assert config_problem() is None


def test_the_pnl_is_labelled_as_monitoring(db: Any) -> None:  # noqa: F811
    on()
    sync_epoch(db)
    assert "monitoring, not a read" in text(db)


def test_a_research_budget_change_is_recorded_not_an_epoch(
    db: Any,  # noqa: F811
) -> None:
    def changes() -> list[dict[str, Any]]:
        return [
            json.loads(r[0])
            for r in db.execute(
                "SELECT payload FROM audit_log WHERE type = 'RESEARCH_BUDGET_CHANGED'"
            )
        ]

    on()
    assert sync_epoch(db) == 1 and changes() == []
    set_bot_setting("research.daily_limit", 7)
    set_bot_setting("runtime.scan_limit", 11)
    assert sync_epoch(db) == 1 and sync_epoch(db) == 1
    (got,) = changes()
    assert got["epoch_id"] == 1
    assert got["changed"] == {
        "research.daily_limit": [50, 7],
        "runtime.scan_limit": [20, 11],
    }
    assert "research budget changed 1 time" in text(db)
