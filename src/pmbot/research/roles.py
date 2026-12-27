"""Run research in the active research.mode (roadmap v0.9).

- single: one research call (the researcher), as before.
- roles: the researcher (same prompt as single) and the resolution analyst run
  in parallel, then the adversarial reviewer reads the researcher's answer.
  Their output is combined here, in Python: the probability is the researcher's,
  unchanged; flags and items are recorded and passed through the policy table
  (role_policy), which in 0.9.0 maps everything to display_only.

A researcher failure fails the run (there is no forecast). A failure of either
other role gives an incomplete roles report: stored and shown, refused for AI
orders, never replaced by a single-mode report."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

from ..db import now_sec, start_of_utc_day
from ..utils.bot_config import num_setting, str_setting
from .evidence import normalize_url
from .parse import extract_json_object
from .role_policy import policy_effects, policy_hash
from .role_prompts import (
    ADVERSARIAL_JSON_SCHEMA,
    ADVERSARIAL_MAX_SEARCHES,
    ADVERSARIAL_SYSTEM_PROMPT,
    RESOLUTION_JSON_SCHEMA,
    RESOLUTION_SYSTEM_PROMPT,
    adversarial_queries,
    adversarial_user_prompt,
    resolution_user_prompt,
)
from .types import (
    AdversarialReview,
    ResearchOutput,
    ResearchProvider,
    ResearchSubject,
    ResolutionReview,
    RoleRun,
    RolesRecord,
    Usage,
)

Mode = Literal["single", "roles"]


def research_mode() -> Mode:
    return "roles" if str_setting("research.mode") == "roles" else "single"


# --- budget -------------------------------------------------------------------


def _worst(provider: ResearchProvider, max_searches: int, researcher: bool) -> Usage:
    if researcher:
        f = getattr(provider, "research_worst_case", None)
    else:
        w = getattr(provider, "worst_case", None)
        f = (lambda: w(max_searches)) if w else None  # noqa: E731
    return f() if f else Usage(llm_calls=1, web_searches=max_searches)


def worst_case(provider: ResearchProvider, mode: Mode) -> Usage:
    """The most one run can use, checked before it starts."""
    u = _worst(provider, 0, researcher=True)
    if mode == "roles":
        u = u.add(_worst(provider, 0, researcher=False))
        u = u.add(_worst(provider, ADVERSARIAL_MAX_SEARCHES, researcher=False))
    return u


def usage_today(db: sqlite3.Connection) -> Usage:
    r = db.execute(
        "SELECT COALESCE(SUM(llm_calls), 0), COALESCE(SUM(web_searches), 0) FROM research_usage WHERE created_at >= ?",
        (start_of_utc_day(),),
    ).fetchone()
    return Usage(llm_calls=int(r[0]), web_searches=int(r[1]))


def tokens_used(
    db: sqlite3.Connection, start: int, end: int | None = None
) -> dict[str, int]:
    """Tokens the providers reported in a period, held refreshes and shadows included.
    `unknown`: runs that used some nobody counted (they failed, or a role did).
    `measured*`: the complete runs alone, for what one costs."""
    full = "charged = 'measured' AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL"
    r = db.execute(
        f"""SELECT SUM(input_tokens), SUM(output_tokens),
                   SUM(charged != 'rejected' AND NOT ({full})), SUM({full}),
                   SUM(CASE WHEN {full} THEN input_tokens END),
                   SUM(CASE WHEN {full} THEN output_tokens END)
            FROM research_usage WHERE created_at >= ? AND created_at < ?""",
        (start, end if end is not None else 2**62),
    ).fetchone()
    names = "input output unknown measured measured_input measured_output"
    return {k: int(v or 0) for k, v in zip(names.split(), r, strict=True)}


def affordable_runs(
    db: sqlite3.Connection,
    provider: ResearchProvider,
    mode: Mode,
    wanted: int,
    reserved: Usage | None = None,
) -> tuple[int, str | None]:
    """How many of `wanted` runs fit in today's LLM-call and web-search caps at
    their worst case, and which cap cut them (None if all fit). A run that might
    not fit is not started: a role is never cut off midway."""
    w, used = worst_case(provider, mode), usage_today(db)
    if reserved is not None:  # runs already planned but not yet recorded
        used = used.add(reserved)
    n, why = wanted, None
    for key, need, have in (
        ("research.max_llm_calls_per_day", w.llm_calls, used.llm_calls),
        ("research.max_web_searches_per_day", w.web_searches, used.web_searches),
    ):
        if need <= 0:
            continue
        cap = int(num_setting(key))
        fit = max(0, (cap - have) // need)
        if fit < n:
            n = fit
            why = f"{key} ({cap}) reached: {have} used today, a {mode} run may use up to {need}"
    return n, why


def record_usage(
    db: sqlite3.Connection,
    market_id: str,
    mode: Mode,
    usage: Usage,
    report_id: int | None,
    charged: Literal["measured", "partial", "worst_case", "rejected"],
    error: str | None = None,
) -> None:
    db.execute(
        """INSERT INTO research_usage (created_at, market_id, research_mode, report_id, llm_calls, web_searches, input_tokens, output_tokens, charged, error)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            now_sec(),
            market_id,
            mode,
            report_id,
            usage.llm_calls,
            usage.web_searches,
            usage.input_tokens,
            usage.output_tokens,
            charged,
            error,
        ),
    )
    if usage.waits or usage.waited_seconds:
        from ..db.repo import audit

        audit(
            db,
            "RESEARCH_WAITED",
            market_id,
            {
                "report_id": report_id,
                "waits": usage.waits,
                "waited_seconds": usage.waited_seconds,
            },
        )


def failure_text(err: BaseException | str) -> str:
    """One line for a failed run: the error type and message, shortened."""
    text = err if isinstance(err, str) else f"{type(err).__name__}: {err}"
    return " ".join(text.split())[:300]


def record_failure(
    db: sqlite3.Connection,
    market_id: str,
    mode: Mode,
    provider: ResearchProvider,
    err: BaseException | str,
    *,
    shadow: bool = False,
) -> str | None:
    """A research run that produced no report: charged its worst case (what it
    used is unknown) with the reason, and a RESEARCH_FAILED audit, so a failure
    under cron is visible afterwards (`pmbot run --status`, the audit log).

    An account error (research.account) was refused before any work: it is
    charged nothing ('rejected') and its short reason is returned, so the
    caller can stop research; otherwise None. A run that never started because
    the provider was known to be busy is charged nothing either."""
    from ..db.repo import audit
    from .account import account_problem
    from .busy import ProviderBusy

    blocked = account_problem(err) if isinstance(err, BaseException) else None
    why = failure_text(err)
    busy = err if isinstance(err, ProviderBusy) else None
    if blocked or (busy and not busy.started):
        record_usage(db, market_id, mode, Usage(), None, "rejected", why)
    else:
        record_usage(
            db, market_id, mode, worst_case(provider, mode), None, "worst_case", why
        )
    audit(
        db,
        "RESEARCH_FAILED",
        market_id,
        {
            "research_mode": mode,
            "shadow": shadow,
            "provider": provider.name,
            "model": provider.model,
            "error": why,
            "blocked": blocked,
        }
        | ({"waits": busy.waits, "waited_seconds": busy.waited} if busy else {}),
    )
    return blocked


def record_not_started(
    db: sqlite3.Connection, provider: ResearchProvider, markets: int
) -> None:
    """Markets left alone because the provider was busy (`run --status`)."""
    from ..db.repo import audit

    audit(
        db,
        "PROVIDER_BUSY",
        None,
        {"provider": provider.name, "model": provider.model, "not_started": markets},
    )


def record_blocked(
    db: sqlite3.Connection, provider: ResearchProvider, reason: str
) -> None:
    """Research stopped for the rest of this scan by an account error: one
    RESEARCH_BLOCKED audit, which `pmbot run --status` shows until a research
    run succeeds again."""
    from ..db.repo import audit

    audit(
        db,
        "RESEARCH_BLOCKED",
        None,
        {"provider": provider.name, "model": provider.model, "reason": reason},
    )


# --- roles --------------------------------------------------------------------


def _parse_role(
    text: str, model: type[ResolutionReview] | type[AdversarialReview]
) -> Any:
    raw = extract_json_object(text)
    if model is AdversarialReview:
        for it in raw.get("items") or []:
            if isinstance(it, dict):
                # pmbot sets these, never the model
                it.pop("source_verified", None)
                it.pop("url_in_results", None)
                it.pop("source_origin", None)
    return model.model_validate(raw)


def _run_role(
    provider: ResearchProvider,
    role: Literal["resolution", "adversarial"],
    subject: ResearchSubject,
    out: ResearchOutput | None,
) -> tuple[RoleRun, ResolutionReview | AdversarialReview | None]:
    from ..history.versions import role_prompt_hash

    h = role_prompt_hash(role)
    call_json = getattr(provider, "call_json", None)
    if call_json is None:
        return (
            RoleRun(
                role=role,
                ok=False,
                error="provider cannot run research roles",
                prompt_hash=h,
            ),
            None,
        )
    searches = ADVERSARIAL_MAX_SEARCHES if role == "adversarial" else 0
    try:
        if role == "resolution":
            call = call_json(
                RESOLUTION_SYSTEM_PROMPT,
                resolution_user_prompt(subject),
                RESOLUTION_JSON_SCHEMA,
            )
            parsed: ResolutionReview | AdversarialReview = _parse_role(
                call.text, ResolutionReview
            )
        else:
            assert out is not None
            call = call_json(
                ADVERSARIAL_SYSTEM_PROMPT,
                adversarial_user_prompt(subject, out),
                ADVERSARIAL_JSON_SCHEMA,
                search_queries=adversarial_queries(subject),
                slugs=subject.slugs,
                max_searches=searches,
            )
            review = _parse_role(call.text, AdversarialReview)
            found = {normalize_url(u) for u in call.result_urls}
            # The forecaster's sources that its own search returned (evidence
            # check): a reviewer citing one did not invent it, but did not find it.
            unverified = {normalize_url(u) for u in out.unverified_sources}
            forecaster = (
                {normalize_url(s.url) for s in out.sources} - unverified
                if out.evidence_mode == "web"
                else set()
            )
            for it in review.items:
                if it.source_url:
                    u = normalize_url(it.source_url)
                    it.url_in_results = u in found
                    it.source_origin = (
                        "reviewer_search"
                        if u in found
                        else "forecaster_source" if u in forecaster else "not_found"
                    )
            parsed = review
    except Exception as err:  # noqa: BLE001 — a failed role makes the report incomplete
        # What it used before failing is unknown: charge its worst case.
        worst = _worst(provider, searches, researcher=False)
        return (
            RoleRun(
                role=role,
                ok=False,
                error=str(err)[:300],
                prompt_hash=h,
                usage=worst.to_dict(),
                charged="worst_case",
            ),
            None,
        )
    return (
        RoleRun(
            role=role,
            ok=True,
            prompt_hash=h,
            usage=call.usage.to_dict(),
            raw_answer=call.text,
            served_model=call.served_model,
            evidence=call.evidence,
        ),
        parsed,
    )


def run_research(
    provider: ResearchProvider, subject: ResearchSubject, mode: Mode | None = None
) -> ResearchOutput:
    """One research run in `mode` (default: the active research.mode)."""
    from ..history.versions import prompt_hash

    mode = mode or research_mode()
    if mode == "single":
        out = provider.research(subject)
        return out.model_copy(
            update={"research_mode": "single", "prompt_hash": prompt_hash()}
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_out = pool.submit(provider.research, subject)
        f_res = pool.submit(_run_role, provider, "resolution", subject, None)
        res_run, resolution = f_res.result()
        out = f_out.result()  # a researcher failure fails the run
    adv_run, adversarial = _run_role(provider, "adversarial", subject, out)
    researcher_run = RoleRun(
        role="researcher", ok=True, prompt_hash=prompt_hash(), usage=out.usage or {}
    )
    record = RolesRecord(
        complete=res_run.ok and adv_run.ok,
        resolution=resolution if isinstance(resolution, ResolutionReview) else None,
        adversarial=adversarial if isinstance(adversarial, AdversarialReview) else None,
        runs=[researcher_run, res_run, adv_run],
        policy_hash=policy_hash(),
    )
    record.effects = policy_effects(record)
    total = Usage()
    for r in record.runs:
        total = total.add(Usage.from_dict(r.usage))
    notes = list(out.normalization_notes)
    for r in (res_run, adv_run):
        if not r.ok:
            notes.append(
                f"Research role '{r.role}' failed ({r.error}): the roles report is incomplete"
            )
    return out.model_copy(
        update={
            "research_mode": "roles",
            "prompt_hash": prompt_hash(),
            "roles": record,
            "usage": total.to_dict(),
            "normalization_notes": notes,
        }
    )


def charge_kind(out: ResearchOutput) -> Literal["measured", "partial"]:
    """'partial' when a failed role was charged its worst case."""
    runs = out.roles.runs if out.roles else []
    return "partial" if any(r.charged == "worst_case" for r in runs) else "measured"


def roles_summary(out: ResearchOutput) -> dict[str, Any] | None:
    """Compact view for events and --json consumers."""
    r = out.roles
    if r is None:
        return None
    return {
        "complete": r.complete,
        "resolution_flags": (
            [f.model_dump() for f in r.resolution.flags] if r.resolution else None
        ),
        "adversarial_items": (
            [i.model_dump() for i in r.adversarial.items] if r.adversarial else None
        ),
        "effects": [e.model_dump() for e in r.effects],
        "policy_hash": r.policy_hash,
        "prompt_hashes": {run.role: run.prompt_hash for run in r.runs},
        "failed": {run.role: run.error for run in r.runs if not run.ok},
    }
