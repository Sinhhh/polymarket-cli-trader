"""Interactive terminal: bare or /slash commands run directly, anything else goes to
the conversational agent. (The Kalshi bot uses a full-screen TUI; this is a lighter
prompt_toolkit REPL with history and the same command set.)"""

from __future__ import annotations

import json
import shlex
import sys
import threading

from prompt_toolkit import PromptSession
from prompt_toolkit.history import FileHistory

from ..agent.agent import AgentEvent, AgentSession, create_agent
from ..db import get_db
from ..llm.providers import current_model
from ..setup.wizard import run_setup_wizard
from ..utils.env import (
    default_paper_mode,
    has_trading_keys,
    live_opt_in_notice,
    private_key_problem,
)
from ..utils.fmt import c
from ..utils.paths import app_path, ensure_app_home
from .dispatch import RunContext, run_command
from .parse_args import COMMANDS, ArgError, parse_args
from .prompt import confirm


def _split(line: str) -> list[str]:
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


def _on_event(e: AgentEvent) -> None:
    if e.type == "tool_start":
        sys.stdout.write(
            c.dim(f"  ↳ {e.name} {json.dumps(e.input, default=str)[:100]}\n")
        )
    elif e.type == "server_tool":
        sys.stdout.write(c.dim(f"  ↳ {e.name}\n"))
    elif e.type == "notice":
        sys.stdout.write(c.yellow(f"  {e.message}\n"))
    sys.stdout.flush()


def run_repl() -> None:
    db = get_db()
    paper = default_paper_mode()
    mode = (
        c.red("LIVE trading enabled")
        if not paper
        else (
            "PAPER mode"
            if has_trading_keys()
            else "no wallet: PAPER mode (research + paper only)"
        )
    )
    print(c.bold("\nPolymarket Trading Bot CLI"))
    problem = private_key_problem()
    if problem:
        print(c.yellow(f"⚠ {problem}"))
    notice = live_opt_in_notice()
    if notice:
        print(c.yellow(f"ⓘ {notice}"))
    print(
        c.dim(
            f'model {current_model()} · {mode} · type "help" for commands, or just ask a question. Ctrl+D to exit.\n'
        )
    )

    ensure_app_home()
    session: PromptSession[str] = PromptSession(
        history=FileHistory(str(app_path("history")))
    )
    agent: AgentSession | None = None

    while True:
        try:
            line = session.prompt("> ").strip()
        except KeyboardInterrupt:
            continue  # Ctrl+C clears the line
        except EOFError:
            break  # Ctrl+D exits
        if not line:
            continue
        if line in ("exit", "quit"):
            break
        tokens = _split(line.removeprefix("/"))
        first = tokens[0].lower() if tokens else ""
        stop = threading.Event()
        try:
            if first in ("setup", "init"):
                run_setup_wizard()
            elif first in COMMANDS and first != "chat":
                try:
                    res = run_command(
                        parse_args(tokens),
                        RunContext(db=db, interactive=True, stop=stop),
                    )
                except KeyboardInterrupt:
                    stop.set()  # stops `watch`; other commands just abort
                    print(c.dim("Interrupted."))
                    continue
                if res and res.human:
                    print(res.human)
            else:
                if agent is None:
                    agent = create_agent(
                        db=db,
                        paper=paper,
                        approve=lambda desc: confirm(
                            f"\n{c.yellow('Agent wants to place an order:')} {desc}\nApprove?"
                        ),
                    )
                print(c.dim("thinking…"))
                try:
                    answer = agent.send(line, _on_event)
                except KeyboardInterrupt:
                    print(c.dim("Interrupted."))
                    continue
                print(f"\n{answer}\n")
        except ArgError as err:
            print(c.red(str(err)), file=sys.stderr)
        except Exception as err:  # noqa: BLE001 — the REPL survives any command failure
            print(c.red(f"Error: {err}"), file=sys.stderr)
