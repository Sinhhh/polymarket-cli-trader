"""Repository facts that must not drift apart: CI, the package metadata and the docs.

Standard library only, so these also run with `pytest --noconftest`.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (ROOT / name).read_text("utf-8")


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"factory_{name}", ROOT / "scripts" / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ci_runs_the_oldest_supported_python() -> None:
    floor = re.search(r'requires-python = ">=([\d.]+)"', _read("pyproject.toml"))
    assert floor
    versions = re.findall(
        r'python-version: "([\d.]+)"', _read(".github/workflows/ci.yml")
    )
    assert (
        floor.group(1) in versions
    ), f"requires-python says {floor.group(1)}, CI runs only {sorted(set(versions))}"


def test_ci_runs_the_same_command_as_a_developer() -> None:
    assert "python scripts/check.py" in _read(".github/workflows/ci.yml")


def test_the_advertised_gate_count_is_the_real_one() -> None:
    gates = set(
        re.findall(r'RiskCheck\(\s*"([a-z_]+)"', _read("src/pmbot/risk/gate.py"))
    )
    for name in ("pyproject.toml", "README.md"):
        claimed = {int(n) for n in re.findall(r"(\d+)-gate", _read(name))}
        assert claimed <= {
            len(gates)
        }, f"{name} says {claimed}-gate, gate.py has {len(gates)}: {sorted(gates)}"


def test_check_runs_every_step_and_fails_if_any_fails() -> None:
    check = _script("check")
    ran: list[str] = []

    def fake(argv: list[str]) -> int:
        ran.append(argv[0])
        return 1 if argv[0] == "bad" else 0

    assert check.run([("a", ["bad"]), ("b", ["good"])], fake) == 1
    assert ran == ["bad", "good"]
    assert check.run([("b", ["good"])], fake) == 0


def test_check_counts_a_missing_tool_as_a_failure() -> None:
    check = _script("check")
    assert check.run([("gone", ["pmbot-no-such-tool"])]) == 1


def test_check_uses_the_running_interpreter() -> None:
    for name, argv in _script("check").STEPS:
        assert argv[0] == sys.executable, name
