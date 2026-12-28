"""Hand-rolled argument parser (kept 1:1 with the original CLI): flags may appear
anywhere, --min-edge takes percentage points, prices accept cents."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Literal

COMMANDS = (
    "chat",
    "init",
    "help",
    "search",
    "events",
    "market",
    "book",
    "history",
    "analyze",
    "scan",
    "arb-scan",
    "arb-report",
    "edges",
    "watch",
    "buy",
    "sell",
    "cancel",
    "orders",
    "sync",
    "execution",
    "fee-check",
    "approve",
    "portfolio",
    "review",
    "trades",
    "settle",
    "calibration",
    "memory",
    "backtest",
    "evidence",
    "mandate",
    "kill",
    "resume",
    "config",
    "alerts",
    "status",
    "run",
    "notify",
)

ALIASES = {
    "status": "portfolio",
    "positions": "portfolio",
    "show": "market",
    "orderbook": "book",
    "ask": "chat",
}

VALUE_FLAGS = {
    "--limit",
    "--min-edge",
    "--min-liquidity",
    "--min-price",
    "--max-price",
    "--days",
    "--closing-within",
    "--interval",
    "--category",
    "--tag",
    "--side",
    "--price",
    "--slippage",
    "--model",
    "--export",
    "--mode",
    "--as-of",
    "--amount",
}
BOOL_FLAGS = {
    "--json",
    "--refresh",
    "--paper",
    "--live",
    "--yes",
    "-y",
    "--verbose",
    "--dry-run",
    "--scan",
    "--record",
    "--shadow",
    "--all",
    "--status",
    "--read",
    "--test",
    "--revoke",
}


class ArgError(Exception):
    pass


@dataclass
class ParsedArgs:
    command: str = "chat"
    positionals: list[str] = field(default_factory=list)
    json: bool = False
    refresh: bool = False
    paper: bool | None = (
        None  # None → default_paper_mode() (PM_BOT_LIVE / PM_BOT_PAPER)
    )
    yes: bool = False  # skip confirmations
    verbose: bool = False
    dry_run: bool = False
    scan: bool = False
    record: bool = (
        False  # review: record shadow observations; backtest --mode ab: a fixed read
    )
    shadow: bool = False  # review: the shadow portfolio instead of the ledger
    all: bool = False  # cancel: every open order
    test: bool = False  # notify: send one message on each channel
    status: bool = False  # run: show the runtime's heartbeat, start nothing
    read: bool = False  # evidence: the one read of the plan
    revoke: bool = False  # approve: take every allowance away
    amount: float | None = None  # approve: dollars per contract
    limit: int | None = None
    min_edge: float | None = None  # 0–1 (flag takes percentage points)
    min_liquidity: float | None = None
    min_price: float | None = None  # 0–1 (flag takes cents)
    max_price: float | None = None
    days: float | None = None
    closing_within: float | None = None  # days
    interval: float | None = (
        None  # seconds for watch and arb-scan, minutes for watch --scan and run --paper
    )
    category: str | None = None
    tag: str | None = None
    side: Literal["yes", "no"] | None = None
    price: float | None = None
    slippage: float | None = None
    model: str | None = None
    export: str | None = None
    mode: Literal["signals", "forecast", "kelly", "exits", "ab"] | None = (
        None  # backtest
    )
    as_of: int | None = (
        None  # memory: epoch seconds (flag takes an ISO date/time or epoch)
    )


def _to_number(flag: str, v: str) -> float:
    try:
        n = float(v)
    except ValueError:
        n = math.nan
    if not math.isfinite(n):
        raise ArgError(f'{flag} expects a number, got "{v}"')
    return n


def parse_as_of(v: str) -> int:
    """An ISO date or date-time (UTC when no zone is given), or epoch seconds."""
    from datetime import UTC, datetime

    try:
        return int(float(v))
    except ValueError:
        pass
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise ArgError(
            f'--as-of expects an ISO date/time or epoch seconds, got "{v}"'
        ) from None
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return int(t.timestamp())


def parse_price_input(v: str) -> float:
    """Accept 0.42, 42 (cents) or 42¢ for prices."""
    s = re.sub(r"[¢c$]", "", v, flags=re.IGNORECASE).strip()
    try:
        n = float(s)
    except ValueError:
        n = math.nan
    if not math.isfinite(n) or n <= 0:
        raise ArgError(f'Invalid price "{v}" — use 0.42 or 42 (cents)')
    p = n / 100 if n >= 1 else n
    if p <= 0 or p >= 1:
        raise ArgError(f'Price must be between 1¢ and 99¢, got "{v}"')
    return round(p, 4)


def parse_args(argv: list[str]) -> ParsedArgs:
    out = ParsedArgs()
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        flag, inline = a.split("=", 1) if a.startswith("--") and "=" in a else (a, None)
        if flag in BOOL_FLAGS:
            if flag == "--json":
                out.json = True
            elif flag == "--refresh":
                out.refresh = True
            elif flag == "--paper":
                out.paper = True
            elif flag == "--live":
                out.paper = False
            elif flag in ("--yes", "-y"):
                out.yes = True
            elif flag == "--verbose":
                out.verbose = True
            elif flag == "--dry-run":
                out.dry_run = True
            elif flag == "--scan":
                out.scan = True
            elif flag == "--record":
                out.record = True
            elif flag == "--all":
                out.all = True
            elif flag == "--shadow":
                out.shadow = True
            elif flag == "--status":
                out.status = True
            elif flag == "--read":
                out.read = True
            elif flag == "--test":
                out.test = True
            elif flag == "--revoke":
                out.revoke = True
            i += 1
            continue
        if flag in VALUE_FLAGS:
            if inline is None:
                i += 1
                if i >= len(argv):
                    raise ArgError(f"{flag} needs a value")
                v = argv[i]
            else:
                v = inline
            if flag == "--limit":
                out.limit = max(1, math.floor(_to_number(flag, v)))
            elif flag == "--min-edge":
                out.min_edge = _to_number(flag, v) / 100
            elif flag == "--min-liquidity":
                out.min_liquidity = _to_number(flag, v)
            elif flag == "--min-price":
                out.min_price = _to_number(flag, v) / 100
            elif flag == "--max-price":
                out.max_price = _to_number(flag, v) / 100
            elif flag == "--amount":
                out.amount = _to_number(flag, v)
            elif flag == "--days":
                out.days = _to_number(flag, v)
            elif flag == "--closing-within":
                out.closing_within = _to_number(flag, v)
            elif flag == "--interval":
                out.interval = _to_number(flag, v)
            elif flag == "--category":
                out.category = v
            elif flag == "--tag":
                out.tag = v
            elif flag == "--side":
                s = v.lower()
                if s not in ("yes", "no"):
                    raise ArgError("--side must be yes or no")
                out.side = "yes" if s == "yes" else "no"
            elif flag == "--price":
                out.price = parse_price_input(v)
            elif flag == "--slippage":
                out.slippage = parse_price_input(v)
            elif flag == "--model":
                out.model = v
            elif flag == "--export":
                out.export = v
            elif flag == "--as-of":
                out.as_of = parse_as_of(v)
            elif flag == "--mode":
                mode = v.lower()
                if mode == "forecast":
                    out.mode = "forecast"
                elif mode == "kelly":
                    out.mode = "kelly"
                elif mode == "exits":
                    out.mode = "exits"
                elif mode == "signals":
                    out.mode = "signals"
                elif mode == "ab":
                    out.mode = "ab"
                else:
                    raise ArgError(
                        "--mode must be signals, forecast, kelly, exits or ab"
                    )
            i += 1
            continue
        if a.startswith("--"):
            raise ArgError(f"Unknown flag {a}. Run `pmbot help`.")
        rest.append(a)
        i += 1

    if rest:
        first = rest[0].lower()
        cmd = ALIASES.get(first) or (first if first in COMMANDS else None)
        if not cmd:
            raise ArgError(f'Unknown command "{rest[0]}". Run `pmbot help`.')
        out.command = cmd
        out.positionals = rest[1:]
    return out


@dataclass
class TradeArgs:
    ref: str
    shares: float
    side: Literal["yes", "no"]
    price: float | None = None


def parse_trade_args(a: ParsedArgs) -> TradeArgs:
    """buy/sell positionals: <market> <shares> [price] [yes|no] — price and side in
    either order; --price/--side flags also work."""
    if len(a.positionals) < 2:
        raise ArgError(f"Usage: {a.command} <market> <shares> [price] [yes|no]")
    ref, shares_raw, *extra = a.positionals
    try:
        shares = float(shares_raw)
    except ValueError:
        shares = math.nan
    if not math.isfinite(shares) or shares <= 0:
        raise ArgError(f'Invalid share count "{shares_raw}"')
    price, side = a.price, a.side
    for x in extra:
        lx = x.lower()
        if lx in ("yes", "no"):
            side = "yes" if lx == "yes" else "no"
        else:
            price = parse_price_input(x)
    return TradeArgs(
        ref=ref, shares=math.floor(shares * 100) / 100, side=side or "yes", price=price
    )
