"""spec/LiveOrder.tla stays tied to the code and to its checker. TLC itself runs in
CI (`model` job), or by hand: python scripts/check_model.py --jar tla2tools.jar"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = (ROOT / "spec" / "LiveOrder.tla").read_text("utf-8")

_spec = importlib.util.spec_from_file_location(
    "check_model", ROOT / "scripts" / "check_model.py"
)
assert _spec and _spec.loader
check_model = importlib.util.module_from_spec(_spec)
sys.modules["check_model"] = check_model
_spec.loader.exec_module(check_model)


def test_every_step_names_a_function_that_exists() -> None:
    named = re.findall(r"\[([\w/]+\.py):(\w+)\]", SPEC)
    assert len(named) > 10
    for rel, name in named:
        tree = ast.parse((ROOT / "src" / "pmbot" / rel).read_text("utf-8"))
        functions = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        assert name in functions, f"{rel}:{name} is gone: read its step in the spec"


def test_every_property_is_broken_by_some_change() -> None:
    broken = {c.breaks for c in check_model.CASES}
    assert broken >= {*check_model.SAFETY, "NotMistaken", "Settles"} - {"TypeOK"}


def test_every_change_in_the_spec_is_tried() -> None:
    changes = set(re.findall(r'"((?:no|one|timeout|kill)_\w+)"', SPEC))
    assert changes == {c.change for c in check_model.CASES} - {"none"}


@pytest.mark.parametrize(
    ("output", "found"),
    [
        ("Error: Invariant KillStopsBuys is violated.", "KillStopsBuys"),
        ("Error: Temporal properties were violated.", "Settles"),
        ("Model checking completed. No error has been found.", None),
    ],
)
def test_the_checker_reads_tlc(output: str, found: str | None) -> None:
    assert check_model.broken(output) == found


def test_output_that_proves_nothing_is_an_error() -> None:
    with pytest.raises(RuntimeError):
        check_model.broken("Error: Could not find or load main class tlc2.TLC")
