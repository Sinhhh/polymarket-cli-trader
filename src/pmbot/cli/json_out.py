"""Uniform JSON envelope for --json (scripts and agents). Exit code 0 on success, 1 on failure."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def to_jsonable(v: Any) -> Any:
    """Dataclasses, pydantic models, Decimals, dates and tuples → plain JSON values."""
    if isinstance(v, BaseModel):
        return to_jsonable(v.model_dump())
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return {
            f.name: to_jsonable(getattr(v, f.name))
            for f in dataclasses.fields(v)
            if f.metadata.get("json", True)  # json=False: kept in memory only
        }
    if isinstance(v, dict):
        return {str(k): to_jsonable(x) for k, x in v.items()}
    if isinstance(v, list | tuple | set):
        return [to_jsonable(x) for x in v]
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, str | int | float | bool) or v is None:
        return v
    return str(v)


def to_json(v: Any, indent: int | None = 2) -> str:
    return json.dumps(to_jsonable(v), indent=indent, ensure_ascii=False)


def wrap_success(command: str, data: Any) -> dict[str, Any]:
    return {"ok": True, "command": command, "data": data, "timestamp": _iso_now()}


def wrap_error(command: str, code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "command": command,
        "error": {"code": code, "message": message},
        "timestamp": _iso_now(),
    }


_CODES = {
    "ArgError": "INVALID_ARGS",
    "MarketNotFoundError": "NOT_FOUND",
    "MarketLookupError": "UPSTREAM_UNAVAILABLE",
    "OrderRejectedError": "ORDER_REJECTED",
    "TradingNotConfiguredError": "NOT_CONFIGURED",
    "ResearchBudgetExceededError": "BUDGET_EXCEEDED",
    "ResearchBlockedError": "RESEARCH_BLOCKED",
}


def error_code(err: BaseException) -> str:
    return _CODES.get(type(err).__name__, "ERROR")
