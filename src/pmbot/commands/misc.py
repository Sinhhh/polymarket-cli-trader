from __future__ import annotations

import contextlib
import csv
import sqlite3
import time

from ..cli.parse_args import ArgError, ParsedArgs
from ..db.repo import audit, recent_alerts
from ..eval.backtest import run_backtest
from ..eval.calibration import compute_calibration
from ..eval.settle import sync_settlements
from ..polymarket.normalize import market_probability
from ..polymarket.public import fetch_markets_by_ids
from ..risk.mandate import engage_kill_switch, mandate_status, release_kill_switch
from ..utils.bot_config import (
    coerce_setting,
    is_setting_key,
    list_settings,
    set_bot_setting,
)
from ..utils.fmt import Column, c, fmt_edge, fmt_pct, fmt_signed_usd, format_table
from .types import CommandResult


def _f3(v: float | None) -> str:
    return "--" if v is None else f"{v:.3f}"


def _pct_or_dash(v: float | None) -> str:
    return "--" if v is None else fmt_pct(v, 1)


def handle_config(a: ParsedArgs) -> CommandResult:
    key = a.positionals[0] if a.positionals else None
    value = a.positionals[1] if len(a.positionals) > 1 else None
    if not key:
        settings = list_settings()
        human = format_table(
            [Column("Setting"), Column("Value", "right"), Column("")],
            [
                [
                    s["key"],
                    "(unset)" if s["value"] == "" else str(s["value"]),
                    c.dim("default") if s["isDefault"] else c.cyan("custom"),
                ]
                for s in settings
            ],
        )
        return CommandResult({s["key"]: s["value"] for s in settings}, human)
    if not is_setting_key(key):
        raise ArgError(f'Unknown setting "{key}". Run `config` to list settings.')
    if value is None:
        cur = next(s for s in list_settings() if s["key"] == key)["value"]
        return CommandResult({key: cur}, f"{key} = {cur}")
    v = coerce_setting(key, value)
    set_bot_setting(key, v)
    return CommandResult({key: v}, f"{c.green('✓')} {key} = {v}")


def handle_mandate(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    if a.command == "kill":
        engage_kill_switch()
        audit(
            db,
            "KILL_SWITCH",
            None,
            {"on": True, "reason": " ".join(a.positionals) or None},
        )
        return CommandResult(
            mandate_status(db),
            c.red(
                "■ Kill switch ON — all new orders are refused. `resume` to re-enable."
            ),
        )
    if a.command == "resume":
        release_kill_switch()
        audit(db, "KILL_SWITCH", None, {"on": False})
        return CommandResult(
            mandate_status(db),
            f"{c.green('▶')} Kill switch OFF — trading re-enabled (mandate caps still apply).",
        )
    s = mandate_status(db)
    human = "\n".join(
        [
            c.bold("Mandate"),
            f"  Kill switch            {c.red('ON') if s['kill_switch'] else c.green('off')}",
            f"  Max shares / order     {s['max_shares_per_order']:g}",
            f"  Max notional / order   ${s['max_notional_per_order']:g}",
            f"  Max daily loss         ${s['max_daily_loss']:g}",
            f"  Realized P&L today     {fmt_signed_usd(s['realized_pnl_today'])} (paper {fmt_signed_usd(s['paper_realized_pnl_today'])})",
            c.dim("  Change with: config mandate.max_notional_per_order 250"),
        ]
    )
    return CommandResult(s, human)


def handle_settle(db: sqlite3.Connection) -> CommandResult:
    s = sync_settlements(db)
    return CommandResult(
        s,
        f"Checked {s.checked} markets · settled {s.positions_settled} positions ({fmt_signed_usd(s.realized_pnl)}) · "
        f"labeled {s.edges_resolved} resolved markets in edge history"
        + (
            f" · recorded {s.resolutions_recorded} verified outcomes"
            + (
                f" ({s.resolutions_unverified} closed but not yet verified)"
                if s.resolutions_unverified
                else ""
            )
            if s.resolutions_recorded or s.resolutions_unverified
            else ""
        ),
    )


def handle_calibration(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    cal = compute_calibration(db, a.paper)
    if cal.n == 0:
        return CommandResult(
            cal,
            "No settled positions with a model view at entry yet. Trade (or paper-trade) analyzed markets, then run `settle` after they resolve.",
        )
    lines = [
        c.bold(
            f"Calibration — {cal.n} settled positions{' (paper)' if a.paper else ''}"
        ),
        f"  Brier (model)   {_f3(cal.brier_model)}",
        f"  Brier (market)  {_f3(cal.brier_market)}",
        f"  Skill vs market {_pct_or_dash(cal.skill)}",
        f"  Realized P&L    {fmt_signed_usd(cal.realized_pnl)}",
        "",
        format_table(
            [
                Column("Category"),
                Column("N", "right"),
                Column("Brier model", "right"),
                Column("Brier mkt", "right"),
                Column("Skill", "right"),
            ],
            [
                [
                    x.category,
                    str(x.n),
                    _f3(x.brier_model),
                    _f3(x.brier_market),
                    _pct_or_dash(x.skill),
                ]
                for x in cal.by_category
            ],
        ),
        "",
        c.bold("Reliability"),
        *(
            f"  {fmt_pct(b.lo)}–{fmt_pct(b.hi)}  n={b.n}  forecast {fmt_pct(b.mean_forecast)}  observed {fmt_pct(b.observed_rate)}"
            for b in cal.reliability
        ),
    ]
    return CommandResult(cal, "\n".join(lines))


def handle_backtest(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    # Refresh outcomes first so resolved markets score against settlement.
    with contextlib.suppress(Exception):  # offline backtest still works on what we have
        sync_settlements(db)
    days = a.days or 15
    opts = {
        "days": days,
        "min_edge": a.min_edge if a.min_edge is not None else 0.005,
        "min_price": a.min_price if a.min_price is not None else 0.05,
        "max_price": a.max_price if a.max_price is not None else 0.95,
        "category": a.category,
    }
    base = run_backtest(db, **opts)  # type: ignore[arg-type]
    # Mark unresolved signals to the current price.
    open_ids = list(
        dict.fromkeys(s.market_id for s in base.signals if s.outcome is None)
    )
    # Unresolved signals are usually on markets that are still open; ask for both
    # states (the old closed-only fetch never found them). Marking to market is
    # best effort: a failed fetch leaves those signals unpriced.
    prices: dict[str, float] = {}
    for m in fetch_markets_by_ids(open_ids, closed=None).markets.values():
        p = market_probability(m)
        if p is not None:
            prices[m.id] = p
    r = run_backtest(db, **opts, current_prices=prices)  # type: ignore[arg-type]
    if a.export:
        with open(a.export, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "market_id",
                    "slug",
                    "model_prob",
                    "market_prob",
                    "edge",
                    "side",
                    "outcome",
                    "now",
                    "pnl",
                ]
            )
            for s in r.signals:
                w.writerow(
                    [
                        s.market_id,
                        s.slug or "",
                        s.model_prob,
                        s.market_prob,
                        s.edge,
                        s.side,
                        "" if s.outcome is None else s.outcome,
                        "" if s.now is None else s.now,
                        "" if s.pnl is None else s.pnl,
                    ]
                )
    ci = (
        f" [95% CI {fmt_pct(r.hit_rate_ci[0], 1)}–{fmt_pct(r.hit_rate_ci[1], 1)}]"
        if r.hit_rate_ci
        else ""
    )

    def outcome(s: object) -> str:
        o = getattr(s, "outcome", None)
        return (
            ("YES" if o else "NO")
            if o is not None
            else fmt_pct(getattr(s, "now", None))
        )

    lines = [
        c.bold(f"Backtest — {days:g}-day lookback over this bot's own edge history"),
        f"  Markets        {r.markets} ({r.resolved} resolved, {r.unresolved} unresolved)",
        f"  Brier (model)  {_f3(r.brier_model)}",
        f"  Brier (market) {_f3(r.brier_market)}",
        f"  Skill score    {_pct_or_dash(r.skill)}",
        f"  Hit rate       {_pct_or_dash(r.hit_rate)}{ci}",
        f"  Flat-bet P&L   {fmt_signed_usd(r.flat_bet_pnl)} per-share sum (ROI {_pct_or_dash(r.flat_bet_roi)})",
        "",
        (
            format_table(
                [
                    Column("Market", max_width=46),
                    Column("Model", "right"),
                    Column("Then", "right"),
                    Column("Edge", "right"),
                    Column("Outcome/Now", "right"),
                    Column("P&L", "right"),
                ],
                [
                    [
                        s.question or s.slug or s.market_id,
                        fmt_pct(s.model_prob),
                        fmt_pct(s.market_prob),
                        fmt_edge(s.edge),
                        outcome(s),
                        fmt_signed_usd(s.pnl) if s.pnl is not None else "--",
                    ]
                    for s in r.signals[: a.limit or 25]
                ],
            )
            if r.signals
            else c.dim(
                "No signals in the window. Edges are recorded by analyze/scan/watch --scan."
            )
        ),
        c.dim(f"Exported {len(r.signals)} rows to {a.export}") if a.export else "",
    ]
    return CommandResult(r, "\n".join(x for x in lines if x != ""))


def handle_alerts(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    rows = recent_alerts(db, a.limit or 20)
    human = (
        format_table(
            [
                Column("When"),
                Column("Market", max_width=50),
                Column("Model", "right"),
                Column("Mkt", "right"),
                Column("Edge", "right"),
            ],
            [
                [
                    time.strftime("%Y-%m-%d %H:%M", time.gmtime(r["timestamp"])),
                    r["question"] or r["slug"] or "",
                    fmt_pct(r["model_prob"]),
                    fmt_pct(r["market_prob"]),
                    fmt_edge(r["edge"]),
                ]
                for r in rows
            ],
        )
        if rows
        else "No alerts yet."
    )
    return CommandResult(rows, human)
