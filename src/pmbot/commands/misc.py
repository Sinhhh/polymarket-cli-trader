from __future__ import annotations

import csv
import sqlite3
import time
from typing import Any

from ..cli.parse_args import ArgError, ParsedArgs
from ..db.repo import audit, recent_alerts
from ..eval.backtest import run_backtest
from ..eval.calibration import compute_calibration
from ..eval.exits import ExitBacktest
from ..eval.forecast import (
    CSV_COLUMNS,
    ForecastEvaluation,
    csv_rows,
    evaluate_forecasts,
)
from ..eval.kelly import KellyBacktest
from ..eval.settle import sync_settlements
from ..history.events import outcome_label
from ..history.store import RESOLUTION, events
from ..polymarket.normalize import market_probability
from ..polymarket.public import fetch_markets_by_ids
from ..risk.mandate import engage_kill_switch, mandate_status, release_kill_switch
from ..trading.ledger import UNRESOLVED, orders_needing_sync
from ..utils.bot_config import (
    change_setting,
    coerce_setting,
    config_problem,
    is_setting_key,
    list_settings,
)
from ..utils.fmt import Column, c, fmt_edge, fmt_pct, fmt_signed_usd, format_table
from .types import CommandResult


def _f3(v: float | None) -> str:
    return "--" if v is None else f"{v:.3f}"


def _pct_or_dash(v: float | None) -> str:
    return "--" if v is None else fmt_pct(v, 1)


def handle_config(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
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
        problem = config_problem()
        if problem:
            human = (
                c.red(f"⚠ {problem}. New BUYs are refused until it is fixed.")
                + "\n"
                + human
            )
        return CommandResult({s["key"]: s["value"] for s in settings}, human)
    if not is_setting_key(key):
        raise ArgError(f'Unknown setting "{key}". Run `config` to list settings.')
    if value is None:
        cur = next(s for s in list_settings() if s["key"] == key)["value"]
        return CommandResult({key: cur}, f"{key} = {cur}")
    if key == "mandate.kill_switch":
        # Not a plain write: `kill` and `resume` are what make it take effect.
        return _kill(db, None) if coerce_setting(key, value) else _resume(db)
    v = change_setting(key, value)
    return CommandResult({key: v}, f"{c.green('✓')} {key} = {v}")


def _kill(db: sqlite3.Connection, reason: str | None) -> CommandResult:
    confirmed = engage_kill_switch(reason)
    audit(
        db,
        "KILL_SWITCH",
        None,
        {"on": True, "reason": reason, "confirmed": confirmed},
    )
    # Already sent, so out of the switch's reach.
    buys = [o for o in orders_needing_sync(db) if o["action"] == "buy"]
    unknown = sum(1 for o in buys if o["status"] in UNRESOLVED)
    resting = len(buys) - unknown
    if confirmed:
        human = (
            "■ Kill switch ON — new exposure is refused: every BUY is blocked. "
            "Sells and cancels still work, so positions can be wound down. "
        )
    else:
        human = (
            "■ Kill switch ON, not confirmed: a BUY that had already started may "
            "still complete. Every later BUY is refused. Run `kill` again to confirm. "
        )
    human += "Resting BUY orders can still fill: `cancel --all` removes them"
    if resting:
        human += f" ({resting} in the ledger)"
    if unknown:
        human += f", and {unknown} BUY(s) with an unknown outcome may be on the exchange: run `sync`"
    return CommandResult(
        {
            **mandate_status(db),
            "confirmed": confirmed,
            "resting_buys": resting,
            "unknown_buys": unknown,
        },
        c.red(human + ". `resume` to re-enable buying."),
    )


def _resume(db: sqlite3.Connection) -> CommandResult:
    release_kill_switch()
    audit(db, "KILL_SWITCH", None, {"on": False})
    return CommandResult(
        mandate_status(db),
        f"{c.green('▶')} Kill switch OFF — buying re-enabled (mandate caps still apply).",
    )


def handle_mandate(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    if a.command == "kill":
        return _kill(db, " ".join(a.positionals) or None)
    if a.command == "resume":
        return _resume(db)
    s = mandate_status(db)
    human = "\n".join(
        [
            c.bold("Mandate"),
            f"  Kill switch            {c.red('ON') if s['kill_switch'] else c.green('off')}",
            *(
                [c.red(f"  ⚠ {s['config_problem']}: new BUYs are refused")]
                if s["config_problem"]
                else []
            ),
            f"  Max shares / order     {s['max_shares_per_order']:g}",
            f"  Max notional / order   ${s['max_notional_per_order']:g}",
            f"  Max daily loss         ${s['max_daily_loss']:g}",
            f"  Realized P&L today     {fmt_signed_usd(s['realized_pnl_today'])} (paper {fmt_signed_usd(s['paper_realized_pnl_today'])}), net of fees",
            *(
                [
                    c.yellow(
                        f"  ⚠ {s['shares_sold_without_basis_today']:g} shares sold today had no cost basis in the "
                        "ledger (bought outside pmbot): their P&L is unknown and not in the figure above"
                    )
                ]
                if s["shares_sold_without_basis_today"]
                else []
            ),
            f"  Fees today             {fees_line(s['fees_today'])} (paper {fees_line(s['paper_fees_today'])})",
            c.dim("  Change with: config mandate.max_notional_per_order 250"),
        ]
    )
    return CommandResult(s, human)


def fees_line(f: dict[str, Any]) -> str:
    """'$0.12 on 3 fills (1 unknown)': known fees and how many are missing."""
    if not f["fills"]:
        return "$0.00"
    unknown = f" ({f['unknown']} unknown)" if f["unknown"] else ""
    return f"${f['total']:.2f} on {f['fills']} fills{unknown}"


def handle_settle(db: sqlite3.Connection) -> CommandResult:
    s = sync_settlements(db)
    return CommandResult(
        s,
        f"Checked {s.checked} markets · settled {s.positions_settled} positions "
        f"({fmt_signed_usd(s.realized_pnl)} net of ${s.fees:.2f} fees"
        + (f"; {s.fees_unknown} with unknown fees" if s.fees_unknown else "")
        + ") · "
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
        )
        + (
            f"\n  {s.splits_waiting} resolved 50/50: settled at $0.50 once a second reading, a day after the first, agrees"
            if s.splits_waiting
            else ""
        )
        + (
            c.yellow(
                f"\n  ⚠ {s.unclear} verified but not at a payout price yet: not settled"
            )
            if s.unclear
            else ""
        )
        + (
            c.red(
                f"\n  ✗ {s.conflicts} now pay something else than was booked: nothing was changed, see `run --status`"
            )
            if s.conflicts
            else ""
        ),
    )


def handle_calibration(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    cal = compute_calibration(db, a.paper)
    if cal.n == 0 and not cal.splits:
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
        f"  Realized P&L    {fmt_signed_usd(cal.realized_pnl)} net of ${cal.fees:.2f} fees"
        + (
            f" ({cal.fees_unknown} positions with unknown fees)"
            if cal.fees_unknown
            else ""
        ),
        *(
            [
                c.dim(
                    f"  {cal.splits} split at $0.50 a share: in the P&L, not in the scores"
                )
            ]
            if cal.splits
            else []
        ),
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


def _resolution_times(db: sqlite3.Connection) -> dict[str, int]:
    """Actual close time per market, from verified RESOLUTION events."""
    out: dict[str, int] = {}
    for e in events(db, RESOLUTION):
        ts = e["payload"].get("closed_ts")
        if e["market_id"] and isinstance(ts, int):
            out.setdefault(e["market_id"], ts)
    return out


def _sync_for_backtest(db: sqlite3.Connection) -> str | None:
    """Refresh outcomes first so resolved markets score against settlement. An
    offline backtest still runs on what is stored, and says so."""
    try:
        sync_settlements(db)
        return None
    except Exception as err:  # noqa: BLE001 — reported, not fatal
        return (
            f"Could not refresh resolutions ({type(err).__name__}: {err})"[:200]
            + "; outcomes may be out of date."
        )


def _num(v: float | None, digits: int = 1) -> str:
    return "--" if v is None else f"{v:.{digits}f}"


def _ab_diff_lines(ev: Any, diff_row: Any) -> list[str]:
    return [
        "",
        c.bold("Paired difference, roles − single (negative = roles better)"),
        format_table(
            [
                Column("Metric"),
                Column("n", "right"),
                Column("Events", "right"),
                Column("Mean", "right"),
                Column("95% CI*", "right"),
            ],
            [
                diff_row("Brier", ev.brier),
                diff_row("Log loss", ev.log_loss),
                diff_row("Brier, first half", ev.first_half),
                diff_row("Brier, second half", ev.second_half),
            ],
        ),
        c.dim(
            f"  * bootstrap over events, none below 30. Outcomes: {ev.yes} YES, {ev.no} NO."
        ),
    ]


def render_ab_evaluation(ev: Any) -> str:
    from ..eval.ab import AbEvaluation

    assert isinstance(ev, AbEvaluation)

    def diff_row(name: str, d: Any) -> list[str]:
        return [name, str(d.n), str(d.events), _num(d.mean, 4), _ci(d.ci, 4)]

    lines: list[str] = [
        c.bold(
            f"Research mode A/B — {ev.window_days:g}-day lookback (each pair: one market, both modes, same time)"
        ),
        f"  Pairs          {ev.sampled_pairs} sampled · {ev.scored_pairs} scored · {ev.unresolved} unresolved",
        f"  Not scored     {ev.missing_arm} missing or incomplete arm · {ev.not_point_in_time} not point-in-time · "
        f"{sum(ev.other_hashes.values())} under other hashes"
        + (f" · {ev.split} split 50/50" if ev.split else ""),
        *(c.yellow(f"  ⚠ {w}") for w in ev.warnings),
    ]
    if ev.sampled_pairs == 0:
        return "\n".join(lines)
    if ev.scored_pairs == 0:
        # Nothing to compare yet: coverage and cost are already known.
        lines += [
            "",
            c.dim(
                "  No scored pair yet: the paired difference appears once a sampled market resolves."
            ),
        ]
    else:
        lines += _ab_diff_lines(ev, diff_row)
    lines += [
        "",
        c.bold("Coverage and cost per forecast"),
        format_table(
            [
                Column("Mode"),
                Column("Sampled", "right"),
                Column("Valid", "right"),
                Column("Coverage", "right"),
                Column("LLM calls", "right"),
                Column("Searches", "right"),
                Column("Tokens in", "right"),
                Column("Tokens out", "right"),
            ],
            [
                [
                    a.mode,
                    str(a.sampled),
                    str(a.valid),
                    _pct_or_dash(a.coverage),
                    _num(a.llm_calls),
                    _num(a.web_searches),
                    _num(a.input_tokens, 0),
                    _num(a.output_tokens, 0),
                ]
                for a in ev.arms.values()
            ],
        ),
    ]
    if ev.breakdowns:
        lines += [
            "",
            c.bold("Breakdowns (Brier difference; rows under 10 pairs are noise)"),
            format_table(
                [
                    Column("By"),
                    Column("Group"),
                    Column("n", "right"),
                    Column("Brier diff", "right"),
                ],
                [
                    [
                        g.dimension,
                        g.key + (" (low n)" if g.low_n else ""),
                        str(g.n),
                        _num(g.brier_diff, 4),
                    ]
                    for g in ev.breakdowns
                ],
            ),
        ]
    for a in ev.arms.values():
        filled = [b for b in a.calibration if b.n]
        if filled:
            lines += [
                "",
                c.bold(f"Calibration, {a.mode} arm (scored pairs)"),
                format_table(
                    [
                        Column("Bucket"),
                        Column("n", "right"),
                        Column("Forecast", "right"),
                        Column("Observed", "right"),
                    ],
                    [
                        [
                            f"{b.lo * 100:.0f}–{b.hi * 100:.0f}%"
                            + (" (low n)" if b.low_n else ""),
                            str(b.n),
                            fmt_pct(b.mean_forecast, 1),
                            fmt_pct(b.observed_rate, 1),
                        ]
                        for b in filled
                    ],
                ),
            ]
    return "\n".join(lines)


def _utc_day(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _ab_reads_lines(ev: Any) -> list[str]:
    """The recorded reads (§9.7): the only ones that count toward §9."""
    from ..eval.ab import reads_summary

    due = "now" if ev.next_read_at is None else _utc_day(ev.next_read_at)
    lines = ["", c.bold("Recorded reads (roadmap §9.7; current hashes)")]
    if ev.recorded is not None:
        lines.append(
            c.green(f"  ✓ Recorded this read ({_utc_day(ev.recorded.created_at)}).")
        )
    if not ev.reads:
        lines.append(
            c.dim(f"  None yet. Record one with --record; next allowed: {due}.")
        )
        return lines
    s = reads_summary(ev.reads)
    direction = {None: "--", True: "same", False: "mixed"}[s["consistent_direction"]]
    lines += [
        format_table(
            [
                Column("Date"),
                Column("Window", "right"),
                Column("Pairs", "right"),
                Column("Brier diff", "right"),
                Column("95% CI", "right"),
                Column("Log loss diff", "right"),
                Column("95% CI", "right"),
                Column("§9.1 line", "right"),
            ],
            [
                [
                    _utc_day(r.created_at),
                    f"{r.window_days:g}d",
                    str(r.scored_pairs),
                    _num(r.brier_diff, 4),
                    _ci(r.brier_ci, 4),
                    _num(r.log_loss_diff, 4),
                    _ci(r.log_loss_ci, 4),
                    "crossed" if r.favours_roles else "--",
                ]
                for r in ev.reads
            ],
        ),
        c.dim(
            f"  {s['crossed']} of {s['reads']} read(s) crossed the line · direction across reads: "
            f"{direction} · next read: {due}"
        ),
    ]
    return lines


def handle_ab_backtest(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    from ..eval.ab import CSV_COLUMNS as AB_CSV_COLUMNS
    from ..eval.ab import ab_warnings, evaluate_ab, record_read
    from ..eval.ab import csv_rows as ab_csv_rows

    note = _sync_for_backtest(db)
    ev = evaluate_ab(db, days=a.days or 180)
    if a.record:
        if ev.scored_pairs == 0:
            # A read with nothing in it would only use up the slot.
            ev.warnings.insert(0, "Not recorded: no scored pair yet.")
        elif ev.next_read_at is None:
            record_read(db, ev)
            ev.warnings = ab_warnings(ev)
        else:
            ev.warnings.insert(
                0,
                f"Not recorded: the next fixed read is due {_utc_day(ev.next_read_at)} "
                "(research.ab_read_every_days). This run is an interim look.",
            )
    if note:
        ev.warnings.insert(0, note)
    human = render_ab_evaluation(ev) + "\n" + "\n".join(_ab_reads_lines(ev))
    if a.export:
        with open(a.export, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(AB_CSV_COLUMNS)
            w.writerows(ab_csv_rows(ev))
        human += "\n" + c.dim(f"Exported {len(ev.pairs)} pairs to {a.export}")
    return CommandResult(ev, human)


def handle_backtest(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    if a.mode == "ab":
        return handle_ab_backtest(a, db)
    if a.mode == "forecast":
        return handle_forecast_backtest(a, db)
    if a.mode == "kelly":
        return handle_kelly_backtest(a, db)
    if a.mode == "exits":
        return handle_exit_backtest(a, db)
    sync_note = _sync_for_backtest(db)
    days = a.days or 15
    opts = {
        "days": days,
        "min_edge": a.min_edge if a.min_edge is not None else 0.005,
        "min_price": a.min_price if a.min_price is not None else 0.05,
        "max_price": a.max_price if a.max_price is not None else 0.95,
        "category": a.category,
        "resolution_times": _resolution_times(db),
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
    if sync_note:
        r.notes.append(sync_note)
    if r.excluded_after_resolution:
        r.notes.append(
            f"{r.excluded_after_resolution} edge row(s) recorded at or after their market closed were left out."
        )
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
        f"  Flat-bet P&L   {fmt_signed_usd(r.flat_bet_pnl)} per-share sum over resolved signals (ROI {_pct_or_dash(r.flat_bet_roi)})",
        (
            f"  Open signals   {fmt_signed_usd(r.mtm_pnl)} marked to today's price over {r.mtm_signals} signal(s) "
            f"(ROI {_pct_or_dash(r.mtm_roi)}) — an estimate, not realized"
            if r.mtm_signals
            else ""
        ),
        *(c.yellow(f"  {n}") for n in r.notes),
        "",
        (
            format_table(
                [
                    Column("Market", max_width=46),
                    Column("Model", "right"),
                    Column("Then", "right"),
                    Column("Edge", "right"),
                    Column("Outcome/Now", "right"),
                    Column("P&L (est. if open)", "right"),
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


_FEE_CLASS = {
    "net": c.green("edge after fees"),
    "gross_only": c.yellow("fees eat it"),
    "fee_unknown": c.yellow("fee unknown"),
}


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
                Column("Net", "right"),
                Column("After fees"),
            ],
            [
                [
                    time.strftime("%Y-%m-%d %H:%M", time.gmtime(r["timestamp"])),
                    r["question"] or r["slug"] or "",
                    fmt_pct(r["model_prob"]),
                    fmt_pct(r["market_prob"]),
                    fmt_edge(r["edge"]),
                    fmt_edge(r["net_edge"]) if r["net_edge"] is not None else "?",
                    _FEE_CLASS.get(r["fee_class"] or "", c.dim("not classified")),
                ]
                for r in rows
            ],
        )
        + "\n"
        + c.dim(
            "Alerts are raised on the gross edge. After fees: edge left after the estimated taker fee at the "
            "market price. Only 'edge after fees' is a candidate to trade; check it with analyze <slug>."
        )
        if rows
        else "No alerts yet."
    )
    return CommandResult(rows, human)


def _ci(ci: tuple[float, float] | None, digits: int = 3) -> str:
    return "--" if ci is None else f"{ci[0]:.{digits}f}–{ci[1]:.{digits}f}"


def _pct_ci(ci: tuple[float, float] | None) -> str:
    return "--" if ci is None else f"{fmt_pct(ci[0])}–{fmt_pct(ci[1])}"


def render_forecast_evaluation(ev: ForecastEvaluation) -> str:
    o = ev.overview
    lines = [
        c.bold(
            f"Forecast evaluation — {o.window_days:g}-day lookback (each research report is one forecast)"
        ),
        f"  Forecasts      {o.total_forecasts} over {o.unique_markets} market(s) in {o.unique_events} event(s) · {o.resolved} scored · {o.unresolved} unresolved",
        f"  Not scored     {o.excluded_after_resolution} made after the close · "
        f"{o.excluded_in_play} made in play · "
        f"{o.excluded_post_scheduled_end} made after the scheduled end"
        + (f" · {o.excluded_split} split 50/50" if o.excluded_split else ""),
        f"  Market price   {o.baseline_after_research} compared with the price after the research · "
        f"{o.baseline_before_research} with the price before it (older reports)",
        *(c.yellow(f"  ⚠ {w}") for w in ev.warnings),
        "",
        c.bold("Scores (lower Brier / log loss is better; skill > 0 beats the market)"),
        format_table(
            [
                Column("Cohort"),
                Column("n", "right"),
                Column("Mkts", "right"),
                Column("Events", "right"),
                Column("Brier", "right"),
                Column("95% CI*", "right"),
                Column("Log loss", "right"),
                Column("Paired", "right"),
                Column("Brier mkt", "right"),
                Column("Skill", "right"),
                Column("95% CI*", "right"),
                Column("LL mkt", "right"),
            ],
            [
                [
                    m.cohort,
                    str(m.n),
                    str(m.markets),
                    str(m.events),
                    _f3(m.brier_model),
                    _ci(m.brier_model_ci),
                    _f3(m.log_loss_model),
                    str(m.n_paired),
                    _f3(m.brier_market),
                    _pct_or_dash(m.skill),
                    _ci(m.skill_ci, 2),
                    _f3(m.log_loss_market),
                ]
                for m in ev.metrics
            ],
        ),
        c.dim(
            "  * bootstrap over events, none below 30. first/latest: one forecast per market; all: every distinct report."
        ),
    ]
    if ev.calibration:
        lines += [
            "",
            c.bold(f"Calibration ({ev.calibration_cohort} forecast per market)"),
            format_table(
                [
                    Column("Bucket"),
                    Column("n", "right"),
                    Column("Mkts", "right"),
                    Column("Forecast", "right"),
                    Column("Observed", "right"),
                    Column("|Error|", "right"),
                    Column("Observed 95% CI", "right"),
                    Column(""),
                ],
                [
                    [
                        f"{fmt_pct(b.lo)}–{fmt_pct(b.hi)}",
                        str(b.n),
                        str(b.markets),
                        fmt_pct(b.mean_forecast, 1),
                        fmt_pct(b.observed_rate, 1),
                        fmt_pct(b.abs_error, 1),
                        _pct_ci(b.observed_ci),
                        c.dim("low n") if b.low_n else "",
                    ]
                    for b in ev.calibration
                ],
            ),
        ]
        rows = [b for b in ev.breakdowns if b.n]
        lines += [
            "",
            c.bold(f"Breakdown ({ev.calibration_cohort} forecast per market)"),
            format_table(
                [
                    Column("By"),
                    Column("Group", max_width=30),
                    Column("n", "right"),
                    Column("Mkts", "right"),
                    Column("Brier", "right"),
                    Column("Log loss", "right"),
                    Column("Forecast", "right"),
                    Column("Observed", "right"),
                    Column(""),
                ],
                [
                    [
                        b.dimension,
                        b.key,
                        str(b.n),
                        str(b.markets),
                        _f3(b.brier_model),
                        _f3(b.log_loss_model),
                        _pct_or_dash(b.mean_forecast),
                        _pct_or_dash(b.observed_rate),
                        c.dim("low n") if b.low_n else "",
                    ]
                    for b in rows
                ],
            ),
        ]
    rg = ev.ranges
    lines += [
        "",
        c.bold("Probability ranges"),
        f"  {rg.with_range} scored forecast(s) with a range, {rg.without_range} without (legacy)"
        + (
            f" · mean width {rg.mean_width * 100:.0f}pp"
            if rg.mean_width is not None
            else ""
        ),
    ]
    if rg.cohorts:
        lines.append(
            format_table(
                [
                    Column("Width"),
                    Column("n", "right"),
                    Column("Mean low–p–high", "right"),
                    Column("Observed", "right"),
                    Column("95% CI", "right"),
                    Column("In mean range", "right"),
                ],
                [
                    [
                        x.width + (c.dim(" (low n)") if x.low_n else ""),
                        str(x.n),
                        f"{fmt_pct(x.mean_low)}–{fmt_pct(x.mean_forecast)}–{fmt_pct(x.mean_high)}",
                        fmt_pct(x.observed_rate, 1),
                        _pct_ci(x.observed_ci),
                        "yes" if x.observed_within_mean_range else "no",
                    ]
                    for x in rg.cohorts
                ],
            )
        )
    lines += [
        c.dim(f"  {rg.note}"),
        "",
        c.dim(
            "Forecast skill only — not trading performance: no spreads, fees, sizing, fills or exits. "
            "Past scores do not prove future profit."
        ),
    ]
    return "\n".join(lines)


def handle_forecast_backtest(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    note = _sync_for_backtest(db)
    ev = evaluate_forecasts(db, days=a.days or 180)
    if note:
        ev.warnings.insert(0, note)
    human = render_forecast_evaluation(ev)
    if a.export:
        with open(a.export, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(CSV_COLUMNS)
            w.writerows(csv_rows(ev))
        human += "\n" + c.dim(f"Exported {len(ev.records)} forecasts to {a.export}")
    return CommandResult(ev, human)


KELLY_CSV_COLUMNS = [
    "policy",
    "decision_event_id",
    "market_id",
    "slug",
    "opened_at",
    "side",
    "shares",
    "vwap",
    "cost",
    "bankroll_at_entry",
    "outcome",
    "pnl",
    "depth_truncated",
]


def handle_kelly_backtest(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    from ..eval.kelly import run_kelly_backtest

    note = _sync_for_backtest(db)
    days = int(a.days or 180)
    bt = run_kelly_backtest(
        db, since=int(time.time()) - days * 86400, category=a.category
    )
    if note:
        bt.warnings.insert(0, note)
    human = render_kelly_backtest(bt, days)
    if a.export:
        n = 0
        with open(a.export, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(KELLY_CSV_COLUMNS)
            for r in bt.results:
                for b in r.bets:
                    n += 1
                    w.writerow(
                        [
                            b.policy,
                            b.decision_event_id,
                            b.market_id,
                            b.slug,
                            b.opened_at,
                            b.side,
                            b.shares,
                            round(b.vwap, 6),
                            round(b.cost, 2),
                            round(b.bankroll_at_entry, 2),
                            (
                                ""
                                if b.payout_yes is None
                                else outcome_label(b.payout_yes)
                            ),
                            "" if b.pnl is None else round(b.pnl, 2),
                            b.depth_truncated,
                        ]
                    )
        human += "\n" + c.dim(f"Exported {n} bets to {a.export}")
    return CommandResult(bt, human)


def render_kelly_backtest(bt: KellyBacktest, days: int) -> str:
    lines = [
        c.bold(
            f"Kelly backtest — last {days} days, ${bt.start_bankroll:,.2f} per policy"
        ),
        c.dim(
            f"{bt.decisions} decision(s) replayed on {bt.markets} market(s) ({bt.resolved_markets} resolved); "
            "held to resolution, net of recorded fees, on the recorded books."
        ),
    ]
    if bt.excluded:
        lines.append(
            c.dim(
                "Left out: "
                + ", ".join(f"{n} {why}" for why, n in sorted(bt.excluded.items()))
            )
        )
    if not bt.decisions:
        lines += [
            "",
            "No replayable decisions yet. Run `analyze` on markets before their event "
            "(with history.enabled and history.book_levels > 0), then `settle` after they resolve.",
        ]
        lines += [c.yellow(w) for w in bt.warnings]
        return "\n".join(lines)
    rows = []
    for r in bt.results:
        g = r.log_growth
        rows.append(
            [
                r.policy.name,
                str(len(r.bets)),
                f"{len(r.resolved)} ({r.wins} won)",
                f"${r.staked:,.2f}",
                fmt_signed_usd(r.pnl),
                "—" if r.roi is None else f"{r.roi * 100:+.1f}%",
                f"${r.equity:,.2f}",
                "—" if g is None else f"{g:+.3f}",
                f"{r.max_drawdown * 100:.1f}%",
                f"${r.open_cost:,.2f}",
            ]
        )
    lines += [
        "",
        format_table(
            [
                Column("Policy"),
                Column("Bets", "right"),
                Column("Resolved", "right"),
                Column("Staked", "right"),
                Column("P&L", "right"),
                Column("ROI", "right"),
                Column("Equity", "right"),
                Column("ln(growth)", "right"),
                Column("Max DD", "right"),
                Column("Open", "right"),
            ],
            rows,
        ),
        "",
    ]
    lines += [
        c.dim(f"  {r.policy.name:<10} {r.policy.description}") for r in bt.results
    ]
    if len(bt.by_source) > 1:
        lines += [
            "",
            c.bold("By source")
            + c.dim("  the pmbot policy, each source on a bankroll of its own"),
            format_table(
                [
                    Column("Source"),
                    Column("Decisions", "right"),
                    Column("Mkts", "right"),
                    Column("Bets", "right"),
                    Column("Resolved", "right"),
                    Column("Staked", "right"),
                    Column("P&L", "right"),
                    Column("ROI", "right"),
                ],
                [
                    [
                        s.source,
                        str(s.decisions),
                        str(s.markets),
                        str(len(s.result.bets)),
                        f"{len(s.result.resolved)} ({s.result.wins} won)",
                        f"${s.result.staked:,.2f}",
                        fmt_signed_usd(s.result.pnl),
                        (
                            "—"
                            if s.result.roi is None
                            else f"{s.result.roi * 100:+.1f}%"
                        ),
                    ]
                    for s in bt.by_source
                ],
            ),
        ]
    lines.append(
        c.dim(
            "Equity counts open positions at cost. Not modelled: mandate caps (but for pmbot), "
            "the drawdown circuit breaker, exits, other takers, depth past the recorded levels."
        )
    )
    lines += [c.yellow(w) for w in bt.warnings]
    return "\n".join(lines)


EXIT_CSV_COLUMNS = [
    "source",
    "rule",
    "position_id",
    "market_id",
    "slug",
    "side",
    "shares",
    "entry",
    "outcome",
    "exit_at",
    "exit_event_id",
    "exit_price",
    "exit_shares",
    "pnl",
    "hold_pnl",
    "vs_hold",
]


def handle_exit_backtest(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    from ..eval.exits import run_exit_backtest

    note = _sync_for_backtest(db)
    days = int(a.days or 180)
    bt = run_exit_backtest(db, since=int(time.time()) - days * 86400)
    if note:
        bt.warnings.insert(0, note)
    human = render_exit_backtest(bt, days)
    if a.export:
        n = 0
        with open(a.export, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(EXIT_CSV_COLUMNS)
            for s in bt.sources:
                for r in s.results:
                    for o in r.outcomes:
                        p = o.position
                        n += 1
                        w.writerow(
                            [
                                p.source,
                                o.rule,
                                p.position_id,
                                p.market_id,
                                p.slug,
                                p.side,
                                p.shares,
                                p.entry,
                                outcome_label(p.payout_yes),
                                o.exit_at or "",
                                o.exit_event_id or "",
                                "" if o.exit_price is None else round(o.exit_price, 6),
                                o.exit_shares,
                                round(o.pnl, 2),
                                round(p.hold_pnl or 0.0, 2),
                                round(o.vs_hold, 2),
                            ]
                        )
        human += "\n" + c.dim(f"Exported {n} rows to {a.export}")
    return CommandResult(bt, human)


def render_exit_backtest(bt: ExitBacktest, days: int) -> str:
    lines = [
        c.bold(
            f"Exit backtest — last {days} days (each rule vs. holding to resolution)"
        ),
        c.dim(
            "Sells the liquidatable shares at the recorded bid VWAP, holds the rest; gross of fees."
        ),
    ]
    if bt.excluded:
        lines.append(
            c.dim(
                "Observations left out: "
                + ", ".join(f"{n} {why}" for why, n in sorted(bt.excluded.items()))
            )
        )
    if not bt.sources:
        lines += [
            "",
            "No recorded review observations yet. Run `pmbot review --shadow --record` (and "
            "`review --paper --record`) on a schedule while positions are open, then `settle` after they resolve.",
        ]
        lines += [c.yellow(w) for w in bt.warnings]
        return "\n".join(lines)
    for s in bt.sources:
        lines += [
            "",
            c.bold(
                f"{s.source}: {s.positions} resolved position(s) in {s.events} event(s), {s.observations} observation(s)"
            )
            + (
                c.dim(f" · {s.open_positions} still open, left out")
                if s.open_positions
                else ""
            ),
        ]
        if not s.positions:
            continue
        rows = []
        for r in s.results:
            ci = (
                "—"
                if r.ci is None
                else f"{fmt_signed_usd(r.ci[0])} to {fmt_signed_usd(r.ci[1])}"
            )
            hold = r.rule.name == "hold"
            rows.append(
                [
                    r.rule.name,
                    "—" if hold else str(r.exits),
                    fmt_signed_usd(r.pnl),
                    "—" if r.roi is None else f"{r.roi * 100:+.1f}%",
                    "—" if hold else fmt_signed_usd(r.vs_hold),
                    "—" if hold else ci,
                    "—" if hold else f"{r.helped}/{r.hurt}",
                ]
            )
        lines.append(
            format_table(
                [
                    Column("Rule"),
                    Column("Exits", "right"),
                    Column("P&L", "right"),
                    Column("ROI", "right"),
                    Column("vs hold", "right"),
                    Column("95% CI*", "right"),
                    Column("Helped/hurt", "right"),
                ],
                rows,
            )
        )
    lines.append("")
    lines += [
        c.dim(f"  {r.rule.name:<15} {r.rule.description}")
        for r in bt.sources[0].results
    ]
    lines.append(
        c.dim(
            "* bootstrap over events (none below 30), of the total difference vs. holding. Net of the taker fee where it was recorded. Not modelled: "
            "the 2¢ slippage cap of the suggested sell, the delay between reviews."
        )
    )
    lines += [c.yellow(w) for w in bt.warnings]
    return "\n".join(lines)
