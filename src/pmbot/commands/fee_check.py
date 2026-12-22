"""`pmbot fee-check`: does the Gamma fee schedule pmbot sizes with agree with the
exchange's own (CLOB `fd`) on the markets pmbot would trade? Read-only.

Net Kelly (v0.6.0) sizes nothing on a market whose schedule is unknown, and an
AI BUY is refused when the two schedules differ or the CLOB's cannot be read.
This report says how many markets that leaves tradable, before relying on it.
It uses the same check as the order path (`polymarket/clob_fees.check_fee_schedule`).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..cli.parse_args import ArgError, ParsedArgs
from ..polymarket.clob_fees import FeeCheckStatus, check_fee_schedule
from ..polymarket.normalize import is_tradable
from ..polymarket.public import list_top_markets
from ..polymarket.types import FeeParams
from ..utils.fmt import Column, c, format_table
from .types import CommandResult

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
STATUSES: tuple[FeeCheckStatus, ...] = (
    "match",
    "mismatch",
    "gamma_unknown",
    "no_condition_id",
    "clob_unavailable",
)


@dataclass
class FeeCheckRow:
    market_id: str
    slug: str | None
    neg_risk: bool
    status: FeeCheckStatus
    gamma_rate: float | None
    gamma_exponent: float | None
    clob_rate: float | None
    clob_exponent: float | None
    detail: str | None


@dataclass
class FeeCheckReport:
    checked_at: str
    checked: int  # tradable markets checked
    skipped_untradable: int
    counts: dict[str, int]
    sizable: int  # status 'match': net Kelly can size an AI BUY
    charging: int  # verified markets with a non-zero taker fee
    rows: list[FeeCheckRow] = field(default_factory=list)


def _rate(f: FeeParams | None) -> tuple[float | None, float | None]:
    return (f.rate, f.exponent) if f is not None else (None, None)


def fee_check_report(limit: int = DEFAULT_LIMIT) -> FeeCheckReport:
    markets = list_top_markets(limit=limit)
    tradable = [m for m in markets if is_tradable(m)]
    rows: list[FeeCheckRow] = []
    for m in tradable:
        chk = check_fee_schedule(m)
        g_rate, g_exp = _rate(chk.gamma)
        c_rate, c_exp = _rate(chk.clob)
        rows.append(
            FeeCheckRow(
                market_id=m.id,
                slug=m.slug,
                neg_risk=m.neg_risk,
                status=chk.status,
                gamma_rate=g_rate,
                gamma_exponent=g_exp,
                clob_rate=c_rate,
                clob_exponent=c_exp,
                detail=chk.detail,
            )
        )
    counts = Counter(r.status for r in rows)
    return FeeCheckReport(
        checked_at=datetime.now(UTC).isoformat(timespec="seconds"),
        checked=len(rows),
        skipped_untradable=len(markets) - len(tradable),
        counts={s: counts.get(s, 0) for s in STATUSES},
        sizable=counts.get("match", 0),
        charging=sum(
            1 for r in rows if r.status == "match" and (r.gamma_rate or 0) > 0
        ),
        rows=rows,
    )


def handle_fee_check(a: ParsedArgs) -> CommandResult:
    limit = a.limit if a.limit is not None else DEFAULT_LIMIT
    if not 1 <= limit <= MAX_LIMIT:
        raise ArgError(f"--limit must be between 1 and {MAX_LIMIT}")
    rep = fee_check_report(limit)
    return CommandResult(rep, render_fee_check(rep))


def _params(rate: float | None, exponent: float | None) -> str:
    return "--" if rate is None else f"{rate:g} ^{exponent:g}"


LABELS: dict[str, str] = {
    "match": "match",
    "mismatch": "MISMATCH",
    "gamma_unknown": "unknown on Gamma",
    "no_condition_id": "no condition id",
    "clob_unavailable": "CLOB unavailable",
}


def render_fee_check(r: FeeCheckReport) -> str:
    head = c.bold(
        f"Fee schedule check — {r.checked} tradable top markets ({r.checked_at})"
    )
    if not r.checked:
        return f"{head}\nNo tradable markets returned."
    pct = r.sizable / r.checked * 100
    lines = [
        head,
        "",
        f"AI BUY can be sized (Gamma = CLOB): {r.sizable}/{r.checked} ({pct:.0f}%), "
        f"{r.charging} of them charge a taker fee.",
        "  " + " · ".join(f"{LABELS[s]} {n}" for s, n in r.counts.items()),
    ]
    if r.skipped_untradable:
        lines.append(c.dim(f"  {r.skipped_untradable} untradable markets not checked."))
    problems = [x for x in r.rows if x.status != "match"]
    if problems:
        lines += [
            "",
            format_table(
                [
                    Column("Market", max_width=None),
                    Column("Neg-risk"),
                    Column("Status"),
                    Column("Gamma"),
                    Column("CLOB"),
                ],
                [
                    [
                        x.slug or x.market_id,
                        "yes" if x.neg_risk else "",
                        LABELS[x.status],
                        _params(x.gamma_rate, x.gamma_exponent),
                        _params(x.clob_rate, x.clob_exponent),
                    ]
                    for x in problems
                ],
            ),
        ]
    lines += [
        "",
        c.dim(
            "Read-only. Fee parameters as rate ^exponent (fee per share = rate × (p(1−p))^exponent). "
            "Only 'match' markets can be bought by analyze or the agent: net Kelly never sizes on the gross edge. "
            "The same check runs again before every AI BUY. --json lists every market."
        ),
    ]
    return "\n".join(lines)
