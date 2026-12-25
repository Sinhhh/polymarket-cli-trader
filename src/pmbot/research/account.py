"""Account errors: the provider refused the account, not the request.

Missing credentials, a rejected key (401), no permission (403), an unknown model
(404) or a spent credit balance fail every research run the same way, so a scan
stops research at the first one rather than failing market after market. The
API refused the request before doing any work, so such a run is charged nothing
(research_usage.charged = 'rejected'), unlike a failure after the request ran,
which is still charged its worst case."""

from __future__ import annotations

import re

import anthropic
import openai


class ResearchBlocked(RuntimeError):
    """Research cannot run on this account until the user fixes it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def account_problem(err: BaseException) -> str | None:
    """A short reason when `err` is an account error, else None."""
    if isinstance(err, ResearchBlocked):
        return err.reason
    msg = str(err)
    if isinstance(err, TypeError) and "authentication method" in msg:
        # Raised by the SDK before any request when no credential resolves.
        return (
            "no Anthropic credentials (set ANTHROPIC_API_KEY in ~/.polymarket-bot/.env)"
        )
    if isinstance(err, anthropic.AuthenticationError):
        return "Anthropic API key rejected (401)"
    if isinstance(err, anthropic.PermissionDeniedError):
        return "Anthropic API key has no permission for this request (403)"
    if isinstance(err, anthropic.NotFoundError):
        return "model not found (404): check `pmbot config model`"
    if isinstance(err, anthropic.BadRequestError) and "credit balance" in msg.lower():
        return "Anthropic credit balance too low (top up in Console, Plans & Billing)"
    if isinstance(err, openai.APIStatusError):
        return _compatible_problem(err)
    return None


_DAILY = re.compile(r"per[-_ ]?day", re.IGNORECASE)


def _compatible_problem(err: openai.APIStatusError) -> str | None:
    """The same for OpenAI-compatible providers (OpenAI, Gemini, OpenRouter, xAI),
    which share the status codes but not the wording."""
    msg, code = str(err), err.status_code
    low = msg.lower()
    if code == 401 or (code == 400 and "api key" in low):
        return f"LLM API key rejected ({code})"
    if code == 402:
        return "LLM account has no credit for this model (402)"
    # OpenRouter also answers 403 for one prompt its moderation refused.
    if code == 403 and "moderation" not in low and "flagged" not in low:
        return "LLM API key has no permission for this request (403)"
    if code == 404:
        return (
            "model not available to this account (404): check `pmbot config model` "
            "and the provider's privacy settings"
        )
    # A quota spent for the day, unlike a limit per minute or a busy provider.
    if code == 429 and (err.code == "insufficient_quota" or _DAILY.search(msg)):
        return "LLM quota used up (429)"
    return None
