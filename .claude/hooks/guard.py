#!/usr/bin/env python3
"""Claude Code PreToolUse hook: ask the person before a command or file access that can
reach real money or secrets.

A seatbelt, not a security boundary: a script or an unusual shell construct gets past it.
The boundary is that an agent's environment holds no private key.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import PurePosixPath

LAUNCHERS = {"pmbot", "polymarket-bot", "pmbot.cli.main"}
# Words that may stand before the program in a shell command.
WRAPPERS = {
    "env",
    "sudo",
    "nohup",
    "time",
    "exec",
    "command",
    "xargs",
    "uv",
    "run",
    "timeout",
    "nice",
    "python",
    "python3",
}
WRAPPERS |= {
    "do",
    "then",
    "else",
    "elif",
    "if",
    "while",
    "until",
    "!",
    "{",
    "$",
    "poetry",
    "pipx",
}
ORDERS = {"buy", "sell", "cancel"}
SECRETS = re.compile(r"POLYMARKET_PRIVATE_KEY|PM_BOT_LIVE|\.polymarket-bot(?![\w-])")
ENV_FILE = re.compile(
    r"(?:^|[\s/'\"=<>])\.env(?!\.example)(?:\.[\w-]+)?(?=$|[\s'\";|&)])"
)


def _segments(line: str) -> list[tuple[list[str], bool]]:
    """(words, stdin is redirected or piped) for each simple command of one line."""
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    out: list[tuple[list[str], bool]] = []
    words: list[str] = []
    piped = False
    for token in lex:
        if token and set(token) <= set(";&|()"):
            out.append((words, piped))
            words, piped = [], token == "|"
        elif token.startswith("<"):
            piped = True
        else:
            words.append(token)
    out.append((words, piped))
    return out


def _arguments(words: list[str]) -> list[str] | None:
    """The arguments given to pmbot, or None when this command does not run it."""
    for i, word in enumerate(words):
        if PurePosixPath(word).name in LAUNCHERS:
            return words[i + 1 :]
        if not (
            word.startswith("-")
            or "=" in word
            or word.replace(".", "").isdigit()
            or PurePosixPath(word).name in WRAPPERS
        ):
            return None
    return None


def _pmbot_reason(args: list[str], piped: bool) -> str | None:
    positional = [a for a in args if not a.startswith("-")]
    first = positional[0] if positional else None
    if first in ("help", "search"):
        return None
    if "--live" in args:
        return "pmbot with --live uses the real account"
    if first is None:
        return "pmbot reads its commands from a pipe or a file" if piped else None
    paper = "--paper" in args
    if first in ORDERS and not paper:
        return f"pmbot {first} without --paper can use real money"
    if ("--yes" in args or "-y" in args) and not paper:
        return "pmbot --yes accepts a trade without asking"
    if first == "approve" and any(
        a.split("=")[0] in ("--amount", "--revoke") for a in args
    ):
        return "pmbot approve changes what contracts may take from the wallet"
    if first == "resume":
        return "pmbot resume releases the kill switch"
    if first == "init" or (first == "config" and len(positional) > 2):
        return f"pmbot {first} changes settings or keys"
    return None


def bash_reason(command: str) -> str | None:
    if SECRETS.search(command) or ENV_FILE.search(command):
        return "the command names keys, the live switch or pmbot's data folder"
    for line in command.splitlines():
        try:
            segments = _segments(line)
        except ValueError:
            if "pmbot" in line or "polymarket-bot" in line:
                return "a pmbot command that this hook cannot read"
            continue
        for words, piped in segments:
            # A quoted script, as in `bash -c '...'`.
            for word in words:
                script = words[0] in ("bash", "sh", "zsh") and (
                    "pmbot " in word or "polymarket-bot " in word
                )
                if script and (reason := bash_reason(word)):
                    return reason
            args = _arguments(words)
            if args is not None and (reason := _pmbot_reason(args, piped)):
                return reason
    return None


def file_reason(path: str) -> str | None:
    p = PurePosixPath(path)
    if (p.name == ".env" or p.name.startswith(".env.")) and p.name != ".env.example":
        return "this file holds keys"
    if ".polymarket-bot" in p.parts:
        return "this is pmbot's data folder (keys, risk settings, ledger)"
    return None


def main() -> int:
    event = json.load(sys.stdin)
    tool_input = event.get("tool_input") or {}
    if event.get("tool_name") == "Bash":
        reason = bash_reason(str(tool_input.get("command", "")))
    else:
        reason = file_reason(str(tool_input.get("file_path", "")).replace("\\", "/"))
    if reason:
        decision = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": reason,
        }
        print(json.dumps({"hookSpecificOutput": decision}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
