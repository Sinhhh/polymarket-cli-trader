from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class CommandResult:
    data: Any  # dataclasses / pydantic models are converted by cli.json_out.to_jsonable
    human: str  # human-readable rendering for the terminal
    exit_code: int = 0  # the process exit code (`run` uses 1–4; see commands/run.py)
