from __future__ import annotations

import os
from pathlib import Path

from ..cli.prompt import ask, confirm
from ..utils.env import home_env_path, is_valid_private_key
from ..utils.fmt import c
from ..utils.paths import ensure_app_home


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _key_env_for(model: str) -> str | None:
    if model.startswith("gemini-"):
        return "GOOGLE_API_KEY"
    if model.startswith("grok-"):
        return "XAI_API_KEY"
    if model.startswith("openrouter/"):
        return "OPENROUTER_API_KEY"
    if model.startswith("ollama:"):
        return None
    return "OPENAI_API_KEY"


def run_setup_wizard() -> None:
    """Interactive first-run setup. Writes ~/.polymarket-bot/.env with mode 0600.
    Secrets are typed without echo and never printed back."""
    ensure_app_home()
    path = home_env_path()
    env = _read_env_file(path)
    print(c.bold("\nPolymarket Trading Bot — setup\n"))
    print(f"Settings are saved to {path} (readable only by you).\n")

    default_model = env.get("DEFAULT_MODEL") or "claude-sonnet-5-6"
    model = ask(f"Default model [{default_model}]: ") or default_model
    env["DEFAULT_MODEL"] = model

    if model.startswith("claude-"):
        print(
            c.dim(
                "Claude credentials: `ant auth login` (browser sign-in, no key needed) or an ANTHROPIC_API_KEY."
            )
        )
        k = ask("ANTHROPIC_API_KEY (Enter to skip / keep current): ", mask=True)
        if k:
            env["ANTHROPIC_API_KEY"] = k
    else:
        key_name = _key_env_for(model)
        if key_name:
            k = ask(f"{key_name} (Enter to keep current): ", mask=True)
            if k:
                env[key_name] = k
        t = ask(
            "TAVILY_API_KEY for web research (optional, Enter to skip): ", mask=True
        )
        if t:
            env["TAVILY_API_KEY"] = t

    print(c.bold("\nPolymarket wallet"))
    print(
        c.dim(
            "Research and paper trading work without a wallet. To trade live, use a DEDICATED wallet with limited funds."
        )
    )
    if confirm("Configure a Polymarket private key for live trading?"):
        pk = ask("POLYMARKET_PRIVATE_KEY (0x…): ", mask=True)
        if pk:
            env["POLYMARKET_PRIVATE_KEY"] = pk
        w = ask(
            "Account wallet (proxy/safe address from polymarket.com/settings; Enter = signer's Deposit Wallet): "
        )
        if w:
            env["POLYMARKET_WALLET"] = w
        else:
            env.pop("POLYMARKET_WALLET", None)
    live = is_valid_private_key(env.get("POLYMARKET_PRIVATE_KEY", "")) and confirm(
        "Make LIVE (real-money) trading the default? Otherwise commands use paper "
        "and live needs --live each time.",
    )
    # Live is opt-in (PM_BOT_LIVE). Drop the pre-opt-in PM_BOT_PAPER switch, so
    # an old PM_BOT_PAPER=true cannot silently override the choice made here.
    env.pop("PM_BOT_PAPER", None)
    env["PM_BOT_LIVE"] = "true" if live else "false"

    body = "\n".join(
        [
            "# Written by `pmbot init`. Do not commit this file.",
            *(f"{k}={v}" for k, v in env.items()),
            "",
        ]
    )
    # Create with 0600 from the start so the secret is never world-readable, even briefly.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
    os.chmod(path, 0o600)
    print(
        f"\n{c.green('✓')} Saved. Try: {c.cyan('pmbot search bitcoin')} · {c.cyan('pmbot analyze <slug>')} · {c.cyan('pmbot')} (chat)\n"
    )
