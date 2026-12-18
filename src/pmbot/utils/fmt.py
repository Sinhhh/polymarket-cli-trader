"""Terminal formatting helpers. Colors are disabled when stdout is not a TTY or NO_COLOR is set."""

from __future__ import annotations

import math
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal


def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _wrap(code: int) -> Callable[[str], str]:
    return lambda s: f"\x1b[{code}m{s}\x1b[0m" if _use_color() else s


class c:  # noqa: N801 — mirrors the short `c.green(...)` helper style
    bold = staticmethod(_wrap(1))
    dim = staticmethod(_wrap(2))
    red = staticmethod(_wrap(31))
    green = staticmethod(_wrap(32))
    yellow = staticmethod(_wrap(33))
    blue = staticmethod(_wrap(34))
    magenta = staticmethod(_wrap(35))
    cyan = staticmethod(_wrap(36))


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def visible_length(s: str) -> int:
    return len(_ANSI.sub("", s))


def _pad(s: str, width: int, align: str) -> str:
    gap = max(0, width - visible_length(s))
    return " " * gap + s if align == "right" else s + " " * gap


def _truncate(s: str, max_len: int) -> str:
    if visible_length(s) <= max_len:
        return s
    plain = _ANSI.sub("", s)
    return plain[: max(1, max_len - 1)] + "…"


@dataclass
class Column:
    header: str
    align: Literal["left", "right"] = "left"
    max_width: int | None = (
        60  # None = never truncate (identifiers the user copies, like slugs)
    )


def format_table(columns: Sequence[Column], rows: Sequence[Sequence[str]]) -> str:
    """Box-drawn table. Width is measured on visible characters, so colored cells stay aligned."""

    def cap(i: int) -> int | None:
        return columns[i].max_width if i < len(columns) else 60

    cells = [
        [
            (cell or "") if cap(i) is None else _truncate(cell or "", cap(i) or 60)
            for i, cell in enumerate(r)
        ]
        for r in rows
    ]
    widths = [
        max(
            [visible_length(col.header)]
            + [visible_length(r[i]) if i < len(r) else 0 for r in cells]
        )
        for i, col in enumerate(columns)
    ]

    def line(left: str, mid: str, right: str) -> str:
        return left + mid.join("─" * (w + 2) for w in widths) + right

    def row(vals: Sequence[str], header: bool = False) -> str:
        parts = []
        for i, v in enumerate(vals):
            parts.append(
                f" {_pad(c.bold(v) if header else v, widths[i], columns[i].align)} "
            )
        return "│" + "│".join(parts) + "│"

    return "\n".join(
        [
            line("┌", "┬", "┐"),
            row([col.header for col in columns], True),
            line("├", "┼", "┤"),
            *(row(r) for r in cells),
            line("└", "┴", "┘"),
        ]
    )


def _ok(n: float | None) -> bool:
    return n is not None and math.isfinite(n)


def fmt_pct(p: float | None, digits: int = 0) -> str:
    return f"{p * 100:.{digits}f}%" if _ok(p) and p is not None else "--"


def fmt_price(p: float | None) -> str:
    if not _ok(p) or p is None:
        return "--"
    return f"${p:.3f}" if 0 < p < 0.1 else f"${p:.2f}"


def fmt_usd(n: float | None) -> str:
    if not _ok(n) or n is None:
        return "--"
    sign = "-" if n < 0 else ""
    return f"{sign}${abs(n):,.2f}"


def fmt_compact(n: float | None) -> str:
    if not _ok(n) or n is None:
        return "--"
    a = abs(n)
    if a >= 1e9:
        return f"{n / 1e9:.1f}B"
    if a >= 1e6:
        return f"{n / 1e6:.1f}M"
    if a >= 1e3:
        return f"{n / 1e3:.1f}k"
    return f"{n:.0f}"


def fmt_edge(edge: float | None) -> str:
    """Signed edge in percentage points, colored."""
    if not _ok(edge) or edge is None:
        return "--"
    s = f"{'+' if edge >= 0 else ''}{edge * 100:.1f}pp"
    return c.green(s) if edge > 0 else c.red(s) if edge < 0 else s


def fmt_signed_usd(n: float | None) -> str:
    if not _ok(n) or n is None:
        return "--"
    s = f"{'+' if n >= 0 else ''}{fmt_usd(n)}"
    return c.green(s) if n > 0 else c.red(s) if n < 0 else s


def fmt_date(iso: str | None) -> str:
    return iso[:10] if iso else "--"


def box_header(title: str) -> str:
    return f"\n  {c.bold(title)}\n  {'─' * max(20, visible_length(title))}"


def kv(label: str, value: str, width: int = 20) -> str:
    return f"  {_pad(label, width, 'left')}{value}"


def format_age(epoch_seconds: float) -> str:
    s = max(0, int(time.time()) - int(epoch_seconds))
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"
