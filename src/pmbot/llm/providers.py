"""Model routing by name prefix: claude-* → Anthropic SDK; everything else goes
through the OpenAI SDK against the provider's OpenAI-compatible endpoint."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

from ..utils.bot_config import str_setting

ProviderId = Literal["anthropic", "openai", "google", "xai", "ollama"]

DEFAULT_MODEL = "claude-sonnet-5-6"


@dataclass(frozen=True)
class ResolvedProvider:
    id: ProviderId
    model: str
    api_key_env: str | None
    base_url: str | None = None


def current_model() -> str:
    """`--model` (PM_BOT_MODEL) wins, then `pmbot config model <name>`, then DEFAULT_MODEL from .env, then the built-in default."""
    return (
        (os.environ.get("PM_BOT_MODEL") or "").strip()
        or str_setting("model").strip()
        or (os.environ.get("DEFAULT_MODEL") or "").strip()
        or DEFAULT_MODEL
    )


def resolve_provider(model: str) -> ResolvedProvider:
    if model.startswith("claude-"):
        return ResolvedProvider("anthropic", model, "ANTHROPIC_API_KEY")
    if model.startswith("ollama:"):
        base = (os.environ.get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").rstrip(
            "/"
        )
        return ResolvedProvider("ollama", model[len("ollama:") :], None, f"{base}/v1")
    if model.startswith("gemini-"):
        return ResolvedProvider(
            "google",
            model,
            "GOOGLE_API_KEY",
            "https://generativelanguage.googleapis.com/v1beta/openai/",
        )
    if model.startswith("grok-"):
        return ResolvedProvider("xai", model, "XAI_API_KEY", "https://api.x.ai/v1")
    return ResolvedProvider("openai", model, "OPENAI_API_KEY")


def provider_configured(p: ResolvedProvider) -> bool:
    """Anthropic credentials can come from ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN or
    an `ant auth login` profile, so a missing env var is not proof of missing
    credentials — let the SDK try and report its own error."""
    if p.id == "anthropic" or p.api_key_env is None:
        return True
    return bool((os.environ.get(p.api_key_env) or "").strip())


def assert_provider_configured(model: str) -> ResolvedProvider:
    if model.startswith("openrouter/"):  # else it would be taken for an OpenAI model
        raise RuntimeError(
            f"OpenRouter support was removed ({model}): choose another model, for "
            f"example `pmbot config model {DEFAULT_MODEL}`."
        )
    p = resolve_provider(model)
    if not provider_configured(p):
        raise RuntimeError(
            f"{p.api_key_env} is not set — run `pmbot init` or add it to ~/.polymarket-bot/.env (needed for model {model})."
        )
    return p
