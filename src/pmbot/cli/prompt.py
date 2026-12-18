from __future__ import annotations

import getpass
import sys


def ask(question: str, mask: bool = False) -> str:
    """Read one line; with mask=True the typed secret is not echoed."""
    try:
        return (getpass.getpass(question) if mask else input(question)).strip()
    except EOFError:
        return ""


def confirm(question: str, default_no: bool = True) -> bool:
    if not sys.stdin.isatty():
        return False
    a = ask(f"{question} {'[y/N]' if default_no else '[Y/n]'} ").lower()
    if not a:
        return not default_no
    return a in ("y", "yes")
