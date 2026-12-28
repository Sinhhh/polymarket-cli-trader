# Repository Guidelines

A terminal CLI for Polymarket prediction-market research and trading: market
discovery and edge scanning, LLM-backed analysis, risk-gated order placement,
backtesting, and a conversational agent. Python 3.11+.

## Project Structure

- Entry point: `src/pmbot/cli/main.py` (`main()`, exposed as the `pmbot` and
  `polymarket-bot` scripts in `pyproject.toml`). Flag handling lives in
  `src/pmbot/cli/parse_args.py`; one-shot commands go through
  `src/pmbot/cli/dispatch.py`, the interactive REPL through
  `src/pmbot/cli/repl.py` (prompt_toolkit).
- `src/pmbot/commands/` — one module per command group (`discovery.py`,
  `analyze.py`, `scan.py`, `trade.py`, `portfolio.py`, `review.py`, `watch.py`,
  `misc.py`),
  plus `types.py` (`CommandResult`). Help topics are in `src/pmbot/cli/help.py`;
  shared table rendering is `format_table` in `src/pmbot/utils/fmt.py`.
- `src/pmbot/agent/` — the conversational agent: `tools.py` defines the tools
  (JSON Schema + pydantic validation), `agent.py` runs the manual tool loop
  (Claude via the Anthropic SDK, other providers via the OpenAI SDK).
- `src/pmbot/polymarket/` — the only access to Polymarket, through the official
  `polymarket-client` SDK: `public.py` (read), `trading.py` (signed client),
  `normalize.py` (SDK objects → `PmMarket`/`PmEvent`/`PmOrderBook`),
  `input.py` (slug/URL/ID parsing), `types.py`.
- `src/pmbot/research/` — LLM research and the edge pipeline: `__init__.py`
  (provider choice, cache, daily budget), `anthropic_research.py`,
  `openai_research.py`, `web_search.py` (Tavily + page fetch), `prompt.py`,
  `parse.py` (normalizes the answer before validation), `types.py` (output model,
  range and method helpers, JSON Schema), `anchoring.py` (possible market-price
  anchoring in the answer), `crowd_text.py` (cuts crowd prices from search
  results; every pattern is in `search_hash`), `edge.py`.
- `src/pmbot/db/` — local SQLite (stdlib `sqlite3`): `schema.py` (DDL),
  `__init__.py` (`get_db`/`create_db`), `repo.py` (queries).
- `src/pmbot/risk/` — Kelly sizing (`kelly.py`, including the multiplier that
  drops to quarter-Kelly for uncertain research), the six-check gate
  (`gate.py`), mandate caps and kill switch (`mandate.py`), circuit breaker.
- `src/pmbot/autonomy/` — the paper runtime's order steps (v0.11):
  `reconcile.py` (step 0), `steps.py` (held refresh, exits, entries, quotas, degraded mode,
  decision rows), `epochs.py` (epochs and P&L by epoch), `status.py`
  (`run --status` lines), `evidence.py` (`pmbot evidence`: when the plan's one
  read is due, and its calculation).
- `src/pmbot/ops/` — unattended operation (v0.12): `notify.py` (heartbeat, Telegram,
  `after_cycle`), `clock.py` (skew against the exchange), `backup.py` (daily copy).
  `utils/network.py` retries a cycle's first two reads; never use it for an order.
  `deploy/` holds the systemd units.
- `src/pmbot/trading/` — `orders.py` (`execute_order` = `prepare_order` +
  `commit_prepared`, the single order chokepoint), `bankroll.py` and `liquidation.py` (sell-side VWAP from a book,
  used by `review`).
- `src/pmbot/arb/` — event intelligence, research only (v0.7): `relations.py`
  (structural verification of an event's outcomes), `baskets.py` (YES-on-all /
  NO-on-all baskets at a common size on real asks, with fees), `scanner.py`
  (`arb-scan`, ARB_SCAN history events), `persistence.py` (`arb-report`:
  episodes across recorded scans). See "Event Basket Invariants".
- `src/pmbot/memory/` — forecast experience memory, read-only (v0.8):
  `recall.py` (point-in-time recall with a required `as_of`), used by
  `commands/memory.py`. See "Forecast Memory Invariants".
- `src/pmbot/history/` — point-in-time data for backtesting: `store.py`
  (events in `audit_log`, order-book snapshots in
  `PM_BOT_HOME/snapshots/YYYY-MM-DD.jsonl`), `events.py` (forecast, decision,
  scan-signal and resolution payloads), `snapshots.py`, `review.py` (shadow
  review), `shadow.py` (shadow portfolio: SHADOW_OPEN events from passing
  decisions, `review --shadow`), `versions.py` (strategy version,
  prompt/schema hashes, settings).
  Payloads are built from explicit fields only; never dump config or env.
- Also: `src/pmbot/eval/` (settlement, Brier and log loss, signals backtest,
  `forecast.py` for `backtest --mode forecast`, `kelly.py` for
  `backtest --mode kelly`, `exits.py` for `backtest --mode exits`,
  calibration),
  `src/pmbot/llm/providers.py` (model prefix → provider), `src/pmbot/setup/wizard.py`,
  `src/pmbot/utils/` (paths, env, settings, formatting).
- User data lives under `~/.polymarket-bot/` (override with `PM_BOT_HOME`; see
  `src/pmbot/utils/paths.py`): `config.json`, `polymarket-bot.db`, `history`
  (REPL), `.env`. Always build these paths with `app_path(...)`.

## Build, Test, and Development Commands

- Runtime: Python ≥ 3.11 in a venv. Install with
  `python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'`.
- Run: `.venv/bin/pmbot` (REPL) or `.venv/bin/pmbot <command>`.
- Lint: `.venv/bin/ruff check src tests`. Type-check: `.venv/bin/mypy src`.
  Tests: `.venv/bin/pytest`.
- There are no integration tests; smoke-test against the live public API by
  hand (`pmbot search`, `pmbot market <slug>`, `pmbot book <slug>`). Read
  commands need no keys.
- Run `.venv/bin/python scripts/check.py` before pushing. CI
  (`.github/workflows/ci.yml`) runs that same command on Python 3.11 with
  SQLite 3.37 (the oldest supported Python; keep SQL valid on that SQLite), for every push to `master` and every pull request.

## Coding Style & Conventions

- Python 3.11+, `from __future__ import annotations`, full type hints
  (`mypy` with `check_untyped_defs`). Ruff rules E, F, W, I, B, UP, SIM, line
  length 140.
- Match the surrounding style; keep changes surgical.
- Comment non-obvious logic — especially anything that encodes an upstream API
  quirk — and say why, not what.
- **Every order goes through `execute_order()` in `src/pmbot/trading/orders.py`.**
  Never call `place_limit_order`/`place_market_order` from anywhere else — the
  mandate, kill switch, circuit breaker, ledger and audit log live there.
- Polymarket access only through `polymarket-client` (Polymarket/py-sdk),
  wrapped by `public.py` and `trading.py`. `py-clob-client`, `clob-client` and
  `clob-client-v2` are deprecated/archived — do not add them.
- Order books are normalized best-first on both sides (the CLOB sends best
  levels LAST).
- Research providers must never receive the market price (avoids anchored,
  "mechanical" edge).
- A provider's evidence grade is checked in Python (`research/evidence.check_evidence`),
  called by every provider with the URLs its search returned: A/B is capped at C
  without web results or without one cited source among them. The fields pmbot
  sets itself (`types.PMBOT_SET_FIELDS`) are dropped from the model's answer by
  the parser; a new provider must call `check_evidence` too.
- Research roles (`research.mode=roles`, `research/roles.py`): only the researcher
  produces a probability; the resolution analyst (flags) and the adversarial
  reviewer (counter-evidence) have no probability field. Their output is combined
  in Python, never by another model. What a flag may change goes through
  `research/role_policy.POLICY` only: an unmapped entry is `display_only`, effects
  only tighten (range width, uncertain multiplier, no AI sizing) and never touch the
  probability. Mapping an entry to a sizing effect is its own reviewed change.
  An incomplete roles report fails closed for AI orders, and `latest_report` never
  returns a report of the other mode. Role prompts get neither the market price
  nor forecast memory, and their hashes (`history/versions.role_hashes`) are in
  every roles report.
- Role prompt hashes include the researcher's user template they are built on.
  A failed role is charged its worst case (`RoleRun.charged`). The forecast
  evaluation scores only the active `research.mode`.
- Every research run goes through `research.run_and_store` or, in `scan`,
  `ab.run_pair` + `ab.store_pair`, after the budget check
  (`research_budget_problem`, and `ab.shadow_room` for shadows): a new caller
  must record its usage, and a failed run goes through `roles.record_failure`
  (worst case, `research_usage.error`, a `RESEARCH_FAILED` audit).
  An account error (research/account.py: no credentials, 401/403/404, credit
  balance) is the exception: refused before any work, charged nothing
  ('rejected'), and it stops research for the scan (RESEARCH_BLOCKED).
- A provider's LLM request goes through `Patience.call` (research/busy.py) with the
  SDK's own retries off: a busy provider is waited for, only that request is
  repeated, and one Patience is shared per scan or runtime cycle. Its numbers are
  constants: a new guarded setting would end the running epoch. Never fall back to
  another model: two models in one epoch are two strategies.
- A/B shadows (`research_reports.shadow = 1`, research/ab.py) are only
  evaluated: `latest_report`, `research_runs_today`, alerts, sizing, the forecast
  evaluation and memory never see them. The sampling draw is made before research
  (`ab.draw_sample`). `backtest --mode ab` scores only pairs under the current
  hashes and never decides a default (roadmap v0.9 §9).
- The paper runtime (`commands/run.py`, `pmbot run --paper`) must never import
  or call `execute_order`, `place_*_order` or `sync_live` (a test parses the
  module). One runtime at a time (flock); every cycle writes a `runs` row; a
  failed step never stops the next one. Its order-placing steps live in
  `autonomy/` (see "Autonomy Invariants") and run only with `autonomy.paper` on.
- Only recorded A/B reads (`ab_reads`, `backtest --mode ab --record`, one per
  `research.ab_read_every_days`) count toward §9; the schedule is not reset by a
  hash change, and a run that is not due is never recorded.
- Prices are 0–1 decimals internally; the CLI accepts cents. Collateral is pUSD
  with 6 decimals.
- Settings go in `DEFAULT_SETTINGS` (`src/pmbot/utils/bot_config.py`); read
  them with `num_setting`/`bool_setting`/`str_setting`. `config.json` is risk
  state: it is written atomically (temp file + `os.replace`), and while it
  cannot be read or holds a known setting of the wrong type
  (`config_problem()`), `check_mandate` refuses every BUY. Every numeric
  setting needs an entry in `SETTING_RANGES` (a test enforces it); a stored value
  outside it, or a contradicting pair (`_pair_problems`), is a config problem too. Writes are refused
  then too. Every write goes through `set_bot_setting`/`change_setting`, which
  re-read the file under `config.lock`. A new setting is guarded unless it is
  added to `UNGUARDED`; guarded ones are written under `order.lock`.
- **A live order is signed, its id is stored (`reconcile.expect_order`), then it is
  sent**: the `before_send` hook of `polymarket/trading.py`. Never send first, and
  never send a signed order again. `order_hash` returns an id only if the signature
  confirms it. An expected id the exchange does not know is not proof: `sync` also
  searches, and rejects the order only at a second reading (`MISS_GAP_SECONDS`).
  That the exchange's id equals the hash is **not yet verified with a real order**
  (`ORDER_ID_MISMATCH` audits).
- `risk/live_guard.py` turns the kill switch on after a sync and never off. A reading
  that failed concludes nothing there; in `polymarket/access.py` it refuses the BUY.
- The kill switch is the `KILL` file (`risk/mandate.py`), read with
  `kill_switch_on()`; anything that cannot be read counts as on. The older
  `mandate.kill_switch` setting still turns it on. A live BUY reads it under
  `order.lock` and again right before every send (`_commit_live`); a sell never does.
- **Lock order: `order.lock`, `config.lock`, database** (`utils/locks.py`). A lock
  may be skipped, never taken out of order. `commit_prepared` holds `order.lock`
  for every BUY and uses one copy of the settings, read from disk inside it. No
  other network call belongs under it than the live POST and its read-back.
  Sells and cancels never take it.
- A stale research report (`cache_stale_reason`) is never a fresh signal:
  `scan` (with `--dry-run`, or past the research budget) shows it marked
  stale, and raises no alert, records no edge row and no scan signal from it.
- Agent tool inputs are validated with pydantic before running; model output is
  never trusted.
- Colored table cells must go through `format_table`, which measures visible
  width; padding by raw `len()` breaks alignment on ANSI strings. Identifier
  columns users copy (slugs) use `max_width=None` so they are never truncated.

### Changing a command's flags or signature

Update every one of these together, or the CLI, REPL, agent and docs drift apart:
`src/pmbot/cli/parse_args.py`, `src/pmbot/cli/help.py`,
`src/pmbot/cli/dispatch.py`, the handler in `src/pmbot/commands/`,
`src/pmbot/agent/tools.py` (if the agent exposes it), `README.md`,
`tests/test_parsing.py`.

## Rules and What Enforces Them

When a mistake happens twice, fix it at the highest level that works:
architecture, then types, then a check whose error names the fix, then a test,
and prose only for judgment calls. Add the row here in the same change. A rule
with no check is kept only by review.

| Rule | Enforced by |
|---|---|
| Orders are placed only through `execute_order()` | `tests/test_factory_rules.py` (`order_path`) |
| The Polymarket SDK is imported only under `polymarket/` | `tests/test_factory_rules.py` (`sdk_boundary`) |
| Archived CLOB clients are never used | `tests/test_factory_rules.py` (`old_clients`) |
| pmbot never reads `.claude/` | `tests/test_factory_rules.py` (`claude_folder`) |
| `arb/` never touches the order path | `tests/test_arb.py` |
| The paper runtime module imports no order path | `tests/test_paper_runtime.py` |
| Every numeric setting has a range | `tests/test_setting_ranges.py` |
| CI covers the oldest Python and runs `scripts/check.py` | `tests/test_factory_repo.py` |
| The advertised gate count is the real one | `tests/test_factory_repo.py` |
| SQL stays valid on SQLite 3.37 | CI job with SQLite 3.37 |
| Ask before a command or file that can reach real money or keys | `.claude/hooks/guard.py` (Claude Code only; not a security boundary) |
| Fees, book walks, Kelly sizes and paper cash hold for every input, not only for examples | `tests/test_money_properties.py`; `tests/test_money_bugs.py` proves that each one can fail |
| The CLI works as a user meets it (trade, refuse, kill, settle, confirm) | `scripts/verify_pmbot.py`, run by `tests/test_verify_pmbot.py` |
| A change to money paths, prompts or guards is read closely | `scripts/protected_paths.py` (warns, never fails) |
| Research providers never see the market price | review |
| Lock order: `order.lock`, `config.lock`, database | review |
| No second live order while the first one's outcome is unknown; `rejected` means gone; a confirmed `kill` stops buys | `spec/LiveOrder.tla`, checked by `scripts/check_model.py` in CI (the design only: when a function named there changes, read its step again) |
| A signed order is never sent twice | review |

## Agent Tools

Defined in `src/pmbot/agent/tools.py` (`AGENT_TOOLS`): `search_markets`,
`get_market`, `get_order_book`, `analyze_market`, `recent_edges`, `portfolio`,
`review_positions` (read-only, cached reports only), `place_order` (always asks
the user to approve). Claude uses Anthropic's
server-side `web_search`/`web_fetch`; other providers get the client-side
`web_search` (only with `TAVILY_API_KEY`) and `web_fetch` tools instead.
The client-side `web_fetch` (`research/web_search.fetch_page_text`) fetches
URLs a model chose: it only fetches http(s) to hosts whose every resolved
address is public (`is_global`, not multicast), follows redirects by hand and
checks each hop, and reads at most `MAX_BODY_BYTES`. Keep any new fetch of a
model-chosen URL behind the same check. DNS rebinding between the check and the
connection is not covered: an egress firewall is the remedy where it matters.

## Where Knowledge and Rules Live

- **Python (`src/pmbot/`) runs the system.** Every rule that protects money —
  risk limits, the Kelly cap, exposure, accounting, fees, execution safety —
  is enforced in Python, at `execute_order()` or below it. A rule written only
  in Markdown is a wish, not a control.
- **Runtime prompts are Python.** A prompt the runtime sends to an LLM lives in
  `src/pmbot/research/` (or next to its caller) and is covered by the content
  hash in `history/versions.py`, so every forecast records the prompt that
  made it. pmbot never reads `.claude/` at runtime, and that folder is not
  shipped with the package.
- **`.claude/skills/pmbot/` explains how to operate pmbot**: commands, the
  safety checklist, how to read results. It is not developer documentation.
- **`.claude/skills/verify-pmbot/` explains how to prove a change works** by
  driving the real CLI offline, before a pull request.
- **`AGENTS.md` and `docs/architecture/` explain how to develop pmbot**:
  structure, invariants, conventions, exchange facts verified against the SDK.
- **`docs/references/` records audits of external repositories**, and
  `docs/roadmap/` the planned work per version.

### Using an external repository

References are sources of knowledge, not code to copy, and never become a
dependency just by being studied. Before writing code inspired by one:

1. Check what pmbot and its pinned dependencies already do. The
   `polymarket-client` SDK comes first: it already models fees, order states,
   market metadata and trades. Extend the existing adapter
   (`polymarket/trading.py`, `polymarket/public.py`) rather than adding a
   second client or a parallel module.
2. Write or update its file in `docs/references/` with the six questions:
   - what to learn;
   - what to implement, and where;
   - what to document, and in which layer;
   - what not to import;
   - license and attribution;
   - whether it is already available.
   Record the upstream URL (without tracking parameters), the full commit SHA
   audited and the license. Template: `docs/references/README.md`.
3. Copy code or text only when the license allows it, keeping its notices. No
   license means no copying, only summarising in our own words.
4. Do not create a new package or module for a reference's sake. A new module
   needs a roadmap item that says why the existing ones cannot hold it.

## Known Limitations

Recorded, not yet fixed — each is a separate change, and none may be worked
around silently:

1. (Fixed for AI orders) `execute_order` runs the AI policy itself for sources
   `agent` and `analyze` (`trading/ai_policy.py`): valid report, fresh
   adaptive-Kelly size as a hard cap per position (held shares count),
   six gates, user approval. Manual
   `buy`/`sell` still do not run the six gates.
2. (Fixed) The kill switch (`check_mandate`) refuses buys only; sells and
   cancels still work, and `cancel --all` cancels every open order. Resting
   buy orders can still fill after `kill` until they are cancelled.
3. (Fixed) Risk snapshots carry a `mode` (paper/live); the breaker and the
   drawdown gate read only their own account's snapshot. A BUY refreshes the
   snapshot first and fails closed if it cannot, or if it is older than
   `risk.max_snapshot_age_seconds`.
4. Live positions not opened through pmbot enter the local ledger only when
   `pmbot sync` imports them (origin 'wallet', the wallet's average price);
   until then the concentration gate and `review` do not see them. The total
   exposure cap (`risk/exposure.py`) always does: it reads the wallet and open
   orders, and refuses buys when it cannot.
5. Live fills after submission (resting limit orders, partial fills) are
   booked by `pmbot sync` — by hand, or before a live BUY — not in the
   background: run it before relying on the live ledger. sync reports
   ledger/wallet differences but never corrects them; a mismatched token
   stays blocked for live BUYs until they agree.
8. Fees are estimated, not read: the SDK gives rates, not the fee charged
   per trade, so no fill is `actual` yet (see `docs/architecture/fees.md`).
   Makers are charged like takers unless the market is `taker_only`, and
   rebates are never credited.
6. Sizing uses the CLOB books at analyze time. The book can move before the
   order; `execute_order` re-reads it and the slippage cap bounds the price,
   not the size.
7. The pre-event gate (`research/eligibility.py`) knows an event's start only
   for sports markets (`sports.game_start_time`). Elsewhere it relies on the
   scheduled end, so an event that happens early in a "by <date>" market is
   not detected.

## Execution Quality Invariants

- `execute_order` records a pre-trade estimate on every order
  (`orders.pretrade`, built by `trading/execution.pretrade_estimate` from the
  book the caps were checked on) before it is submitted. A paper order fills
  that walk; a live order never books from it: live fills come only from the
  exchange (post response, order read-back, trades).
- `eval/execution.py` and `pmbot execution` are metrics only: no sizing, gate
  or order reads them. Costs are signed so that + is worse for pmbot.
- `autonomy/fill_check.py` reads the book again after a runtime paper fill and
  records `FILL_CHECK`. Only `pmbot execution` reads it, and a failed check
  never changes an order, a position or the cycle's status.
- A fill booked at the order's limit with no trade record (`price_source`
  'order_limit') has no real price and never enters a price metric.
- Paper vs live compares a live order's stored estimate with its own fills
  (immediate = booked within `eval/execution.IMMEDIATE_SECONDS` of the order;
  later = booked by `sync`). It never creates a paper order, fill or trade, and
  it skips orders whose outcome is unknown or that have no estimate. Orders
  from before schema v5 have no estimate and are never re-estimated.

## Fee Invariants

- `src/pmbot/trading/fees.py` is the only fee computation in `src/`:
  `shares × rate × (p(1−p))^exponent` per match, rounded to 5 decimals. The
  market's parameters come from Gamma (`polymarket/normalize.fee_params`) and
  are stored on the order (`orders.fee_schedule`) when it is placed.
- Every fill has a `fee_source`: `estimated` (computed by `fees.py`),
  `actual` (reserved for a fee read from the exchange; nothing writes it yet)
  or `unknown` (no fee schedule). An unknown fee is NULL, never 0, and every
  total that includes one says so (`FeesPaid.unknown`, `positions.fees_unknown`).
- Accounting is cash-basis: `trades.realized_pnl` and `positions.realized_pnl`
  stay gross, `positions.fees` accumulates the fees of its fills, and the day's
  net P&L is gross − the fees of the day's fills (`realized_pnl_today`). The
  mandate's daily loss, settle and calibration are net; paper cash pays fees.
- Schema v4 marks everything recorded earlier as `unknown`.
- The scan edge net of fees (`research/edge.py`: `EdgeSnapshot.net_edge`) is
  reported and recorded only: the scan signal, filter and alerts use the
  gross edge. An unknown fee schedule gives an unknown net edge.
- Kelly sizing is net (`risk/kelly.py`): every level is priced at
  `c(p) = p + fees.fee_per_share(p)`, the walk, the side, the min-edge cut,
  the position cap and `executable_edge` use c, and `dollars` includes the fee.
  It is never a fixed haircut on the gross size. `fee=None` (unknown schedule)
  sizes nothing: there is no gross fallback. `fee` is a required argument;
  only the Kelly backtest passes `NO_FEES`, on purpose, because recorded
  decisions carry no fee schedule.
- Before an AI BUY, `ai_policy.check_ai_order` compares the Gamma schedule with
  the CLOB's (`polymarket/clob_fees.py`, the one use of the SDK internal
  `fetch_platform_fee_info_sync`) and refuses on a mismatch or when it cannot
  be read. The worst-case bound check is net of the fee at the bound.
  `clob_fees.check_fee_schedule` is that one check: `fee_schedule_mismatch`
  and the read-only `pmbot fee-check` report both use it.
  `tests/test_net_kelly.py` checks `fee_per_share` against the SDK's
  `adjust_buy_amount_for_fees`; update both when the SDK pin moves.

## Event Basket Invariants (`arb/`)

- `arb/` is research only: it never imports `trading.orders`, never calls
  `execute_order`, and never sizes, previews or places an order
  (`tests/test_arb.py` checks the imports). A basket cannot go through the
  order chokepoint as it stands (the correlation gate refuses a second leg of a
  neg-risk event; AI buys need a report and a Kelly cap per market).
- Only `arb/relations.py` decides that a relation is verified, from Gamma
  structure (neg-risk, not augmented, every outcome open and tradable, no
  resolution in progress, not cumulative) — never from wording or an LLM.
  An unverified event is never priced.
- Baskets are priced with `trading/execution.walk_buy` and `trading/fees` at a
  common share count; the best ask alone never decides. A leg fee not verified
  against the CLOB (`clob_fees.check_fee_schedule`), or a set
  `negRiskFeeBips`, leaves the basket unsized: no gross fallback.
- No paper trades for baskets. A later simulation is a separate shadow ledger,
  and only after persistence across scans (`ARB_SCAN`) is measured.
- `arb/persistence.py` (`arb-report`) only reads `ARB_SCAN` events: it never
  turns an episode into a fill or a P&L. An episode's duration is bounded by the
  time between scans, and the report says so.

## Forecast Memory Invariants (`memory/`)

- Every recall takes a required integer `as_of` (`memory/recall.recall`); there
  is no default. A forecast is a memory only if it was made AND its outcome was
  observed by pmbot (`observed_at`, not the market's close) by `as_of`.
- The `as_of` filter runs before any choice or aggregate (one per market,
  stats, recency weights). Nothing about forecasts that are not memories yet is
  returned, not even their count. `tests/test_memory.py` holds the leakage test:
  keep it passing for every new consumer.
- A replay of a past decision passes that decision's time as `as_of`.
- The memory is read-only: no research prompt, Kelly size or gate reads it.
  Feeding it into research changes forecasts and needs its own approval, with
  the prompt change hashed in `history/versions.py` like any runtime prompt.

## Historical Data Invariants

- Recording never changes a decision: the order books `analyze` fetches are
  recorded only; sizing uses the same inputs as before.
- A forecast is a `research_reports` row. Cache hits write no `RESEARCH` event,
  and evaluation never counts edge rows that reuse a report as new forecasts.
- Point-in-time: events carry `decision_at`, `data_at` (local fetch times) and
  `pit_ok`. Evaluation uses only data at or before the forecast/decision time:
  the market baseline is `research_reports.market_prob_at`, and forecasts made
  after the close or the scheduled end are not scored.
- `RESOLUTION` events are written only for outcomes the exchange marks
  resolved, once per market, keeping the close time apart from `observed_at`.
- Orders are not fills (`trading/ledger.py`). `execute_order()` writes an
  `orders` row ('submitting') BEFORE submitting; only fills — each with a
  unique `fill_id` — move positions and write `trades` rows, in one
  transaction. Never book a requested size or an estimated price as a fill.
  A submission that fails without proof of rejection is 'unknown': it blocks
  orders on that token, counts at worst case in the exposure cap, and is
  resolved only by `pmbot sync` (`trading/reconcile.py`). Never resubmit it.
  `reconcile.expect_order` is the last step before the send: it refuses an order that
  a `sync` has given up, or that is past the grace time.
- An order never changes an allowance and is sent at most once (v0.14). Only
  `commands/approve.py` calls `allowance.set_pusd` / `set_tokens`, after a person typed
  the amount in a terminal; `tests/test_allowance.py` checks that no other module does.
  Never call the SDK's `place_*_order` or `post_order_with_allowance_recovery_sync`
  (they grant an unlimited allowance and send again), nor `setup_trading_approvals` (17
  grants). `approve` is no agent tool and `run` never calls it. The typed confirmation
  and the guard hook are not a security boundary: an agent's environment without a
  private key is. `approve` has a client of its own (`existing_wallet_client`),
  the only one with the relayer key: with that key, the SDK's `create` in
  `secure_client` would deploy a wallet for any command, even for a read. After a refusal,
  `allowance.why_refused` only chooses the words; it never changes the order.
- `sync` takes an exchange order for an 'unknown' one only when the order
  read back matches the intent (token, side, price, a limit order's size,
  created within 60s); maker legs are recognised by the wallet address.
- A live market BUY spends dollars (the SDK has no share-sized market BUY):
  `orders.market_buy_amount` sends the book-walk cost of the requested shares
  (rounded up to the cent, at most shares × bound), never shares × bound. More
  shares than requested are booked as the exchange reports them and audited
  as `ORDER_OVERFILL` (`ledger.record_fill`).
- A SELL fill beyond the ledger's position (tokens bought outside pmbot) is
  booked whole and audited as `BASIS_UNKNOWN`; realized P&L covers only the
  shares with a basis (None when none) and is never invented from the wallet.
  `mandate_status` reports today's shares sold without a basis.
- Several processes may reconcile one order at once (`pmbot sync`, the
  auto-sync before a BUY). `reconcile_order` reads the exchange outside any
  transaction, then decides the delta to book INSIDE `atomic()` against the
  ledger as it is then; never book a delta computed from an earlier read. A
  snapshot below the ledger's filled quantity is audited as `LEDGER_MISMATCH`
  and never moves an order's status backwards (a final exchange status still
  applies). Covered by `tests/test_reconcile.py::TestConcurrentSync`.
- A live BUY needs reconciliation health (`reconcile.live_buy_block_reason`):
  a sync at most `orders.max_sync_age_seconds` old, without errors, and no
  mismatch on that token (auto-synced first with `orders.auto_sync`). A gap
  explained by a trade within `risk.wallet_index_lag_seconds` is 'pending',
  not a mismatch. Every BUY must also fit in free cash (live: USDC less open
  BUY orders and unknown submissions). SELLs need neither.
- History code never imports or calls `execute_order()`. Shadow positions are
  audit events only: never ledger rows, never orders, and `review --shadow`
  suggests no sells.
- Paper fills: the paper branch of `execute_order()` walks the book through
  `trading/execution.simulate_paper_fill` (partial fills are `partial`; paper
  orders never rest, the remainder is cancelled). The live
  branch never calls it. Sizing, paper fills and `review`'s liquidation
  estimate share `trading/execution.py`; keep them on that one walk.
- Sizing: `analyze` sizes only on the CLOB books (`kelly_on_books`, walking
  `trading/execution.py`). Never fall back to the Gamma quote for a size:
  without both fresh books the size is zero and the Gamma figures are labelled
  informational. Edge, Kelly and conservative edge use the same VWAP. The
  size also fits the mandate caps measured at the limit price (marginal), as
  `check_mandate` measures them, so the offered order can execute.
- Pre-event gate: `get_research()` refuses a new run (`ResearchBlockedError`)
  unless `market_timing()` allows it; `analyze_market()` also refuses to reuse
  a cached report; `scan` filters before research. Any new path to a provider
  must go through `get_research()` or call `market_timing()` itself. Never use
  a market's `start_date` (its creation time) as the event start.

## Autonomy Invariants (`autonomy/`, roadmap v0.11)

- Every `OrderRequest` the runtime builds is `paper=True, source="runtime"`
  (a test parses `autonomy/` and `commands/run.py`). `prepare_order` refuses a
  runtime order that is not paper, or while `autonomy.paper` is off, before any
  network call; for source `runtime` the AI approval is that setting.
- An order is `prepare_order` (network, no DB writes) then `commit_prepared`
  (one paper transaction: re-checks `stale_prepare` / `held_changed` /
  `limits_changed`, order row, fills, position, audit and the decision row via
  `on_commit`). Nothing in between writes the ledger; a refusal rolls back all of it.
- The runtime computes no risk of its own: it ranks, the order path applies the
  limits. Quotas count decisions by status (filled/partial/pending) and are
  re-counted inside the commit (`recheck`).
- One entry decision per `(market_id, report_id)` (cycle-wide skips are
  `blocked = 1` and do not use the report); one exit decision per
  `(position_id, review_key)`. Both are unique indexes.
- Reconcile never creates, resubmits or replaces an order and never edits a
  fill or a position; anything it cannot finalise is an `AUTONOMY_ANOMALY` that
  blocks entries.
- Exits touch only open paper positions with `source = 'runtime'`, for their
  ledger shares at the time of the sell.
- Changing a guarded setting, the model, a prompt, the Tavily search
  (`versions.search_hash`) or `STRATEGY_VERSION` starts a
  new epoch at the next cycle (`autonomy/epochs.py`); the kill switch does not;
  P&L belongs to the epoch on `positions.epoch_id`.
- An epoch is evidence only with `autonomy.evidence_plan` set and a strategy version
  of v4 or later; otherwise it is a rehearsal. The plan file is hashed: never edit an
  approved `docs/roadmap/p3-evidence-plan.md`.
- An evidence epoch starts only with no paper position open and a plan of the current
  strategy version (`epochs.start_problem`). Its row, the account it starts with, and
  the new high-water mark and daily baseline are one transaction. Nothing else may
  reset them.
- During an evidence epoch only the runtime trades on paper
  (`orders.manual_paper_problem`, checked at prepare and again in the commit).
- `polymarket/categories.py` is the only reader of tags. Every market read asks for
  them (`include_tag=True`): without it `asks_crypto_price` is None, and None is never
  read as "no". Whole tags only, no substring. A change there changes decisions.
- `autonomy/evidence.py` holds each plan's numbers under the hash of its file
  (`PLANS`). Do not change its rules while an evidence epoch runs. Progress output
  never holds a return, P&L or win rate, and nothing of a closed holdout is shown.
  It writes nothing; `commands/evidence.py` records the read, once, on a snapshot.
  A second snapshot needs an `EVIDENCE_READ_REFUSED` on record, and keeps the cut-off.
  The agent does not get it as a tool.
- `ops.notify.after_cycle` runs after the cycle's row is final and never raises: a
  backup or an alert must not change a cycle's status, exit code or ledger. Every
  HTTP call there goes through `ops.bounded`, and its errors are shown by kind only
  (an httpx message holds the URL, and the URL holds the token). Every text goes
  through `redact`. No P&L in a message: P3 forbids looking.
- A step's `warning` is not an alert. A fault that leaves the cycle `ok` and may pass by
  itself goes through `notify._lasting` (3 cycles in a row), from the counts in
  `runs.steps_json`; telling every start and end could send a message an hour.
- `run_scan` counts every fetched market once in `ScanResult.funnel`: a new filter there
  needs its own key.
- `tests/test_replay.py` freezes paper decisions, prompt hashes and guarded defaults.
  A failure means the change alters decisions. Do not regenerate
  `tests/data/replay_v4_1.json` to get green: that needs the user's approval, a
  `STRATEGY_VERSION` bump, a new epoch, and a stated reason for every decision that
  changed (`CHANGED` in the test). `replay_v4.json` holds what v4.0 decided and is
  never written again. The one exception: a new setting whose
  default changes nothing adds its own line to `guarded_defaults`, by hand.
- Research search results never include pages that carry a market or bookmaker price
  (`web_search.is_market_page`, `crowd_text.py`): the forecast must stay independent of the crowd.
- A V1 market trades its CTF token ID even when Gamma also lists position IDs for it
  (`normalize._outcome`); only a V2 market trades the position ID.
- Text pmbot did not write (market fields, search results, another model's answer,
  tool results) enters a prompt only through `llm/untrusted.block`.
- Intervals resample whole events (`eval/clusters.py`), and none is shown below 30.
- A runtime entry's `DECISION` event is written in the same transaction as its
  decision row, with `commands/analyze.build_decision`, the only builder.
- `commit_prepared` refusals `kill_switch`, `settings_changed` and `lock_busy` are
  `blocked = 1`: the report is decided again. A failed read or a moved book is
  `retryable = 1`, at most 3 tries per report; every other refusal is final.
  `OrderUnknownError` fails the step and is never recorded as a refusal.
- A runtime BUY never fills above its recorded limit, the last price Kelly sized.
- Before an AI BUY the market is fetched again: its state after the research
  decides, never the quote the research started from.
- A book's age counts from when pmbot fetched it. The exchange's timestamp is the
  last change (`last_change_at`): recorded, never a reason to refuse.
- `held_refresh` runs only with autonomy on, inside every research cap and
  `autonomy.max_held_refreshes_per_day`, with no A/B shadow; its reports have
  `purpose = 'held_refresh'`.
- A position without a usable view is never sold for that: held to resolution or
  unreviewed. No price stop. Kill, degraded mode and the breaker never block an
  exit. An unknown exit fee is at most a REASSESS.
- The paper account's value is cash plus bids net of fees (`trading/valuation.py`).
  A mark that cannot be read makes it unknown, never cost or the last price.
- Money is booked only through `ledger.settle_position`, at `settle.payout_reading`
  (never `resolved_yes`, which only labels edges). A `settlements` row exists if
  and only if its position is settled. A split (0.5) is money, never a won or lost
  forecast: read outcomes with `schema.resolution_payout`.
- Invariant 10 (positions, orders and decisions agree with the fills) is
  asserted after every test in `tests/test_autonomy.py`, including `kill -9` runs.

## Environment Variables

- Polymarket: `POLYMARKET_PRIVATE_KEY` (signer key, 0x + 64 hex; a malformed or
  placeholder key disables live trading), `POLYMARKET_WALLET` (proxy/safe
  funder address; empty = Deposit Wallet), optional `POLYMARKET_API_KEY`,
  `POLYMARKET_API_SECRET`, `POLYMARKET_API_PASSPHRASE`. `pmbot approve` also reads
  `POLYMARKET_RELAYER_API_KEY` and `POLYMARKET_RELAYER_API_KEY_ADDRESS`.
- Mode: paper is the default (`utils/env.default_paper_mode()`). Live is
  opt-in: `--live` per command, or `PM_BOT_LIVE=true` with a usable private
  key; `PM_BOT_PAPER=true` forces paper even then. A key alone never makes
  orders live. `cancel --all` reaches the exchange whenever a key is set,
  unless `--paper` is explicit; `PM_BOT_HOME`
  moves the data directory; `PM_BOT_MODEL` (set by `--model`) overrides the model.
- LLM: `DEFAULT_MODEL`, `ANTHROPIC_API_KEY` (or `ant auth login`),
  `OPENAI_API_KEY`, `GOOGLE_API_KEY`, `XAI_API_KEY`,
  `OLLAMA_BASE_URL`. Search: `TAVILY_API_KEY`.
- Loaded by `src/pmbot/utils/env.py` from a local `.env` (wins) or
  `~/.polymarket-bot/.env`. Never commit `.env` files or real credentials.

## Testing

- pytest. Tests live in `tests/` as `test_*.py`; `tests/conftest.py` points
  `PM_BOT_HOME` at a temp dir, forces paper mode, clears keys, and resets
  settings before each test.
- Use `create_db(":memory:")` for database tests — never the real DB.
- Stub the network with `set_public_client_for_tests(...)` (a fake
  `PublicClient`); reset it to `None` afterwards.

## Version & Release

- SemVer, version in `pyproject.toml` (`[project] version`). There is no
  release script yet; install from a clone with `pip install -e .` or
  `pipx install .`.
- Pushing a branch of its own needs no confirmation. Opening a pull request,
  pushing to `master`, tagging and publishing do: ask first, each time.
