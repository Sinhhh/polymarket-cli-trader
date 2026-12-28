"""Rules from AGENTS.md that a machine checks. Each check is also run on a violating
example, so a check that stopped working fails here too.

Standard library only, so these also run with `pytest --noconftest`.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "pmbot"

ORDER_CALLS = {"place_limit_order", "place_market_order"}
ORDER_HOMES = {"trading/orders.py", "polymarket/trading.py"}
OLD_CLIENTS = {"py_clob_client", "clob_client", "clob_client_v2", "py_clob_client_v2"}


def _imports(source: str) -> list[tuple[str, list[str]]]:
    """(module, imported names) for every absolute import, at any depth."""
    found: list[tuple[str, list[str]]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [(a.name, []) for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            found.append((node.module or "", [a.name for a in node.names]))
    return found


def order_path(rel: str, source: str) -> list[str]:
    if rel in ORDER_HOMES:
        return []
    used: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            used.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            used |= {a.name for a in node.names}
    return [
        f"{rel}: uses {n}; go through trading.orders.execute_order()"
        for n in sorted(used & ORDER_CALLS)
    ]


def sdk_boundary(rel: str, source: str) -> list[str]:
    if rel.startswith("polymarket/"):
        return []
    return [
        f"{rel}: imports the SDK ({module}); add what you need to pmbot/polymarket/"
        for module, names in _imports(source)
        if module.split(".")[0] == "polymarket"
        # orders.py reads the SDK's error types to tell a refusal from a timeout.
        and not (
            rel == "trading/orders.py"
            and module == "polymarket"
            and names == ["errors"]
        )
    ]


def old_clients(rel: str, source: str) -> list[str]:
    return [
        f"{rel}: imports {module}, which is archived; use polymarket-client"
        for module, _ in _imports(source)
        if module.split(".")[0] in OLD_CLIENTS
    ]


def claude_folder(rel: str, source: str) -> list[str]:
    return [
        f"{rel}: names .claude/, which pmbot never reads; put runtime prompts in research/"
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.search(r"\.claude(/|$)", node.value)
    ]


Rule = Callable[[str, str], list[str]]

VIOLATIONS: list[tuple[Rule, str, str]] = [
    (
        order_path,
        "commands/x.py",
        "from ..polymarket.trading import place_market_order",
    ),
    (order_path, "agent/x.py", "trading.place_limit_order(asset_id='a')"),
    (sdk_boundary, "research/x.py", "from polymarket import PublicClient"),
    (sdk_boundary, "trading/orders.py", "from polymarket import SecureClient"),
    (old_clients, "polymarket/x.py", "import py_clob_client.client"),
    (claude_folder, "research/x.py", "PROMPT = open('.claude/skills/pmbot/SKILL.md')"),
]


@pytest.mark.parametrize(("rule", "rel", "source"), VIOLATIONS)
def test_the_rule_catches_a_violation(rule: Rule, rel: str, source: str) -> None:
    assert rule(rel, source)


@pytest.mark.parametrize("rule", [order_path, sdk_boundary, old_clients, claude_folder])
def test_the_source_obeys(rule: Rule) -> None:
    files = sorted(SRC.rglob("*.py"))
    assert files
    problems = [
        p
        for f in files
        for p in rule(f.relative_to(SRC).as_posix(), f.read_text("utf-8"))
    ]
    assert not problems, "\n".join(problems)


def test_no_archived_client_is_a_dependency() -> None:
    project = (ROOT / "pyproject.toml").read_text("utf-8")
    assert not re.search(r'"(py-)?clob-client', project)
