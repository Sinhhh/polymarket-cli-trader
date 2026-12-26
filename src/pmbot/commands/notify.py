"""`pmbot notify`: which alert channels are set up, and with --test one message on
each (roadmap v0.12 §4.2). Values are never shown."""

from __future__ import annotations

from ..cli.parse_args import ParsedArgs
from ..ops import notify
from ..utils.bot_config import bool_setting
from ..utils.fmt import c
from .types import CommandResult


def handle_notify(a: ParsedArgs) -> CommandResult:
    problem = notify.telegram_problem()
    on = {"heartbeat": notify.heartbeat_on(), "telegram": notify.telegram_on()}
    hint = {
        "heartbeat": f"not set ({notify.HEARTBEAT})",
        "telegram": problem or f"not set ({notify.TOKEN}, {notify.CHAT})",
    }
    muted = not bool_setting("runtime.alerts")
    results: dict[str, str] = {}
    if a.test:
        send = {
            "heartbeat": notify.send_heartbeat,
            "telegram": lambda: notify.send_telegram(
                "pmbot\nTest message: alerts work."
            ),
        }
        results = {k: send[k]() or "delivered" for k, set_ in on.items() if set_}
    lines = [c.bold("Alerts")]
    for name, set_ in on.items():
        text = "set" if set_ else hint[name]
        if name in results:
            ok = results[name] == "delivered"
            text = c.green("delivered") if ok else c.red(f"failed: {results[name]}")
        lines.append(f"  {name:<10} {text}")
    if muted:
        lines.append(c.yellow("  Telegram is muted: runtime.alerts is off"))
    if a.test and not results:
        lines.append(c.red("  Nothing to test."))
    failed = a.test and (
        not results or problem is not None or set(results.values()) != {"delivered"}
    )
    data = {"channels": on, "problem": problem, "muted": muted, "test": results or None}
    return CommandResult(data, "\n".join(lines), exit_code=1 if failed else 0)
