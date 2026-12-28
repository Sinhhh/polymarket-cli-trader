from __future__ import annotations

import signal
import sqlite3
import sys
import threading
from dataclasses import dataclass, field
from types import FrameType

from ..commands.analyze import AnalyzeData, handle_analyze
from ..commands.approve import handle_approve
from ..commands.arb_report import handle_arb_report
from ..commands.arb_scan import handle_arb_scan
from ..commands.discovery import (
    handle_book,
    handle_events,
    handle_history,
    handle_market,
    handle_search,
)
from ..commands.evidence import handle_evidence
from ..commands.execution import handle_execution
from ..commands.fee_check import handle_fee_check
from ..commands.memory import handle_memory
from ..commands.misc import (
    handle_alerts,
    handle_backtest,
    handle_calibration,
    handle_config,
    handle_mandate,
    handle_settle,
)
from ..commands.notify import handle_notify
from ..commands.portfolio import handle_portfolio
from ..commands.review import handle_review
from ..commands.run import EXIT_SIGINT, EXIT_SIGTERM, handle_run
from ..commands.scan import handle_edges, handle_scan
from ..commands.sync import handle_sync
from ..commands.trade import (
    handle_cancel,
    handle_orders,
    handle_trades,
    prepare_trade,
    render_order,
)
from ..commands.types import CommandResult
from ..commands.watch import handle_watch
from ..db import get_db
from ..polymarket.normalize import market_probability
from ..risk.mandate import write_kill_file
from ..trading.orders import OrderRequest, execute_order
from ..utils.env import default_paper_mode
from ..utils.fmt import c
from .help import build_help
from .json_out import error_code, to_json, wrap_error, wrap_success
from .parse_args import ParsedArgs
from .prompt import ask, confirm


@dataclass
class RunContext:
    db: sqlite3.Connection
    interactive: bool  # prompts allowed (TTY and not --json)
    stop: threading.Event = field(default_factory=threading.Event)
    signum: int | None = None  # the signal that set `stop` (run)


def paper_for(a: ParsedArgs) -> bool:
    return a.paper if a.paper is not None else default_paper_mode()


def run_command(a: ParsedArgs, ctx: RunContext) -> CommandResult | None:
    """Run one command and return its result (watch/chat/init stream instead and return None)."""
    db = ctx.db
    paper = paper_for(a)
    cmd = a.command
    if cmd == "help":
        text = build_help(a.positionals[0] if a.positionals else None)
        return CommandResult({"help": text}, text)
    if cmd == "search":
        return handle_search(a)
    if cmd == "events":
        return handle_events(a)
    if cmd == "market":
        return handle_market(a)
    if cmd == "book":
        return handle_book(a)
    if cmd == "history":
        return handle_history(a)
    if cmd == "analyze":
        res = handle_analyze(a, db, paper)
        if ctx.interactive:
            _offer_analyze_trade(res.data, ctx, paper, res.human)
            return CommandResult(res.data, "")
        return res
    if cmd == "scan":
        return handle_scan(
            a,
            db,
            (lambda m: print(c.dim(m), file=sys.stderr)) if ctx.interactive else None,
        )
    if cmd == "edges":
        return handle_edges(a, db)
    if cmd == "watch":
        handle_watch(a, db, ctx.stop)
        return None
    if cmd in ("buy", "sell"):
        preview = prepare_trade(a, db, paper)
        if not a.yes:
            if not ctx.interactive:
                raise RuntimeError(
                    "Refusing to place an order non-interactively without --yes."
                )
            if not confirm(f"{preview.description}\nPlace this order?"):
                return CommandResult({"placed": False}, "Cancelled.")
        o = preview.run()
        return CommandResult(o, render_order(o))
    if cmd == "cancel":
        return handle_cancel(a, db, paper)
    if cmd == "orders":
        return handle_orders()
    if cmd == "sync":
        return handle_sync(a, db, paper)
    if cmd in ("portfolio", "status"):
        return handle_portfolio(a, db, paper)
    if cmd == "review":
        return handle_review(a, db, paper)
    if cmd == "trades":
        return handle_trades(a, db)
    if cmd == "settle":
        return handle_settle(db)
    if cmd == "execution":
        return handle_execution(a, db)
    if cmd == "arb-scan":
        return handle_arb_scan(a, db, ctx.stop)
    if cmd == "arb-report":
        return handle_arb_report(a, db)
    if cmd == "fee-check":
        return handle_fee_check(a)
    if cmd == "approve":
        # The chat sets `interactive` without looking at stdin.
        terminal = ctx.interactive and sys.stdin.isatty()
        return handle_approve(a, db, interactive=terminal, ask=ask)
    if cmd == "calibration":
        return handle_calibration(a, db)
    if cmd == "memory":
        return handle_memory(a, db)
    if cmd == "backtest":
        return handle_backtest(a, db)
    if cmd == "evidence":
        return handle_evidence(a, db)
    if cmd == "notify":
        return handle_notify(a)
    if cmd == "run":
        return handle_run(
            a,
            db,
            ctx.stop,
            on_cycle=None if a.json else print,
            stop_code=lambda: (
                EXIT_SIGTERM if ctx.signum == signal.SIGTERM else EXIT_SIGINT
            ),
        )
    if cmd == "alerts":
        return handle_alerts(a, db)
    if cmd in ("mandate", "kill", "resume"):
        return handle_mandate(a, db)
    if cmd == "config":
        return handle_config(a, db)
    return None  # init / chat are handled by the entrypoint


def _offer_analyze_trade(
    d: AnalyzeData, ctx: RunContext, paper: bool, human: str
) -> None:
    """After an interactive analyze: show the report, then offer the recommended trade if every gate passed."""
    print(human)
    k = d.kelly
    if (
        not k
        or k.shares <= 0
        or not d.risk_gate
        or not d.risk_gate.passed
        or not d.edge
        or d.edge.low_evidence
    ):
        return
    # The limit is the marginal price (last level sized), not the VWAP: a limit at
    # the VWAP would leave the deeper levels unfilled.
    limit = k.limit_price if k.limit_price is not None else k.entry_price
    entry = f"{limit:.3f}" if limit is not None else "?"
    label = f"{'[PAPER]' if paper else '[LIVE]'} BUY {k.shares:g} {k.side.upper()} at ≤ ${entry} (${k.dollars:.2f})"
    if not confirm(f"\n{label} — place it?"):
        return
    o = execute_order(
        ctx.db,
        OrderRequest(
            market=d.market,
            side=k.side,
            action="buy",
            shares=k.shares,
            limit_price=limit,
            paper=paper,
            model_prob=d.report.probability_yes,
            market_prob=market_probability(d.market),
            source="analyze",
            approved=True,  # the user confirmed above
        ),
    )
    print(render_order(o))


def _fail(a: ParsedArgs, err: Exception, *, killed: bool = True) -> int:
    message = str(err) or type(err).__name__
    if a.command == "kill" and not killed:
        message = (
            f"The kill switch is NOT on, its file could not be written: {message}. "
            "Stop pmbot's processes and its cron job yourself"
        )
    elif a.command == "kill":
        # The file was written first, so this is true whatever failed after it.
        message = (
            "Kill switch is ON, not confirmed: a BUY that had already started may "
            f"still complete. Run `kill` again to confirm. {message}"
        )
    if a.json:
        print(to_json(wrap_error(a.command, error_code(err), message)))
    else:
        print(c.red(f"Error: {message}"), file=sys.stderr)
    return 1


def dispatch(a: ParsedArgs) -> int:
    """One-shot CLI entry: run, print human or JSON, return the exit code."""
    if a.command == "kill":
        # Before the database is opened: a locked or damaged one must not stop it.
        try:
            write_kill_file(" ".join(a.positionals) or None)
        except OSError as err:
            return _fail(a, err, killed=False)
    try:
        db = get_db()
    except Exception as err:  # noqa: BLE001
        if a.command != "kill":
            raise
        return _fail(a, err)
    ctx = RunContext(
        db=db,
        interactive=sys.stdin.isatty() and sys.stdout.isatty() and not a.json,
    )

    # Ctrl+C stops `watch` and `arb-scan --interval` cleanly; for other commands it aborts as usual.
    # `run` stops after the step in progress on the first SIGINT or SIGTERM, and
    # at once on a second one.
    def on_sigint(sig: int, _frame: FrameType | None) -> None:
        if a.command == "run" and not ctx.stop.is_set():
            ctx.signum = sig
            ctx.stop.set()
        elif a.command == "watch" or (
            a.command == "arb-scan" and a.interval is not None
        ):
            ctx.stop.set()
        else:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, on_sigint)
    if a.command == "run":
        signal.signal(signal.SIGTERM, on_sigint)
    try:
        res = run_command(a, ctx)
        if res is None:
            return 0
        if a.json:
            print(to_json(wrap_success(a.command, res.data)))
        elif res.human:
            print(res.human)
        return res.exit_code
    except KeyboardInterrupt:
        print(c.dim("Interrupted."), file=sys.stderr)
        return 130
    except (
        Exception
    ) as err:  # noqa: BLE001 — every failure becomes an envelope / message + exit 1
        return _fail(a, err)
