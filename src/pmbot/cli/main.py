from __future__ import annotations

import os
import sys
from importlib.metadata import PackageNotFoundError, version


def _version() -> str:
    try:
        return version("polymarket-trading-bot-cli")
    except PackageNotFoundError:
        return "0.0.0+local"


def main(argv: list[str] | None = None) -> int:
    # Load .env before any module reads os.environ.
    from ..utils.env import home_env_path, load_env, local_env_path

    load_env()
    raw = sys.argv[1:] if argv is None else argv
    if "--version" in raw or "-v" in raw:
        print(_version())
        return 0

    from ..utils.fmt import c
    from .parse_args import ArgError, parse_args

    try:
        args = (
            parse_args(["help"])
            if ("-h" in raw or "--help" in raw)
            else parse_args(raw)
        )
    except ArgError as err:
        print(c.red(str(err)), file=sys.stderr)
        return 1
    if args.model:
        os.environ["PM_BOT_MODEL"] = args.model

    first_run = not home_env_path().exists() and not local_env_path().exists()
    if args.command == "init" or (
        args.command == "chat" and first_run and sys.stdin.isatty()
    ):
        from ..setup.wizard import run_setup_wizard

        run_setup_wizard()
        load_env(override=True)
        if args.command == "init":
            return 0

    from ..utils.env import live_opt_in_notice, private_key_problem

    problem = private_key_problem()
    if problem and args.command not in ("chat", "init", "help"):
        print(
            c.yellow(f"⚠ {problem}"), file=sys.stderr
        )  # stderr keeps --json stdout clean
    notice = live_opt_in_notice()
    if notice and args.paper is None and args.command in _MODE_COMMANDS:
        print(c.yellow(f"ⓘ {notice}"), file=sys.stderr)

    if args.command == "chat":
        from .repl import run_repl

        run_repl()
        return 0
    from .dispatch import dispatch

    return dispatch(args)


# Commands whose result depends on paper vs. live.
_MODE_COMMANDS = frozenset(
    {"buy", "sell", "sync", "portfolio", "status", "positions", "review", "analyze"}
)


if __name__ == "__main__":
    sys.exit(main())
