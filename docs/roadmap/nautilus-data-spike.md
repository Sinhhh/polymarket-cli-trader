# Spike: is NautilusTrader worth adding as the data and execution platform?

Status: **approved 2026-12-26 (draft 2).** Stage 1 is done, see
`spikes/nautilus/README.md`; stage 2 waits for the rehearsal review. Draft 2 changes
the start-up checks (§7), the clock used to match samples (§4), the statement
on credentials (§1.1) and the rules for missing resolutions (§5, §8). This is a
time-limited experiment, not a release: it changes no `src/pmbot` code, no
setting, no database and no `pyproject.toml` entry.

## 0. The question

The strategy is to use an existing platform for what it does well, keep what
pmbot does best, and build only what is missing. NautilusTrader is the only
platform reviewed that supports Polymarket. Before pmbot depends on it, one
question must be answered with measurements:

> Does Nautilus give a correct, self-recovering live view of Polymarket books
> and resolutions, **and is it clearly better than the official SDK pmbot
> already installs?**

The second half matters. `polymarket-client` 0.24 already ships WebSocket
streams for market data, the user's orders and trades, and market resolutions,
with heartbeat, watchdog and reconnect. "Nautilus or write our own WebSocket"
is therefore a false choice. The cheaper alternative is the SDK plus a small
order-book builder, and the spike measures both.

**Passing does not approve a migration.** It only allows a second spec, for
order execution (§9).

### Out of scope

- Orders of any kind: live, sandbox or paper. No execution client is configured.
- Wallet keys and API credentials. None is read, asked for or stored.
- LLM calls, research, Kelly sizing, the paper runtime, the evidence epoch.
- Crypto reference prices, the user channel, and the user's own orders and
  trades. These need credentials (§1.1); the spike uses none of them.
- Redis, Postgres, a VPS, Telegram, a UI.

## 1. What is known before starting

Read from the code and docs on 2026-12-26; not yet tested on live data.

| Fact | Consequence |
|---|---|
| v2 is a release candidate (`2.0.0rc12`). Its README does not recommend release candidates for real capital, and v1 gets only security fixes for about three months after the v2 cutover | Test v2 only, pinned exactly. Real money waits for `2.0.0` final |
| rc12 wheels need Python 3.13 to 3.15 and glibc 2.34 or newer | Separate virtual environment; pmbot stays on its own Python |
| A node is a long-running process, and a blocking Python call delays its event handling | It can never share a process with LLM research |
| It settles only when one outcome has a price of at least 0.999 and the others at most 0.001 | 50/50 resolutions stay unresolved in Nautilus. pmbot must keep its own settlement |
| Resolution polling stops 1800 s after the scheduled end by default | Too short for sports and disputed markets. The spike sets 24 h |
| The licence is LGPLv3; pmbot is MIT | Use it as an unmodified, separately installed package in its own process. No source is copied |
| The SDK delivers raw events and drops the oldest when its queue is full; it keeps no local book | Contender B needs a book builder that detects gaps from the event sequence |

### 1.1 Credentials: none are needed

| Data | Nautilus | SDK | In the spike |
|---|---|---|---|
| Books, price changes, public trades | Data client, no key | `AsyncPublicClient`, no key | yes |
| Market resolutions | Data client, no key | same `MarketSpec` stream, no key | yes |
| Crypto and equity reference prices | PolyBolt: CLOB API key, secret and passphrase | `AsyncSecureClient` | no |
| Own orders and trades | Execution client: wallet key and CLOB credentials | `AsyncSecureClient` | no |

Source: the adapter guide ("CLOB trading credentials are required only for
execution and PolyBolt reference prices") and the SDK code, whose market
subscription frame holds only a type, the asset ids and one feature flag. This
was read, not run: the first check of stage 1 is that both contenders receive a
book with no credential present. **If either one asks for a credential, the
spike stops and reports it.** None is supplied to get past it.

## 2. Design

Three independent processes write append-only JSONL files. A fourth, offline
step compares them. No process can affect another.

```text
A. Nautilus node      (venv A, Python 3.13) ─► nautilus.jsonl ─┐
B. SDK stream + book  (venv B, pmbot)       ─► sdk.jsonl ──────┼─► compare.py ─► report
R. REST reference     (venv B, pmbot)       ─► rest.jsonl ─────┘
```

- **A** loads the chosen markets by `load_ids`, subscribes to book deltas and
  instrument closes, and records book states.
- **B** uses `AsyncPublicClient.subscribe(MarketSpec(..., custom_feature_enabled=True))`
  and a book builder. On a sequence gap, a new `epoch` or a dropped event, it
  discards the book until a fresh snapshot arrives.
- **R** calls pmbot's own `fetch_order_books` once a minute: one batched
  request for all tokens. It is the reference because pmbot trades on it today.

R and B import pmbot only for read functions. They run with `PM_BOT_HOME` set
to a new temporary folder, so the real `~/.polymarket-bot` is never opened.

### Files

Everything lives outside the package, so it is never installed with pmbot:

| Path | Content |
|---|---|
| `spikes/nautilus/README.md` | Exact install and run commands |
| `spikes/nautilus/requirements.txt` | `nautilus_trader==2.0.0rc12` and its dependencies, with hashes |
| `spikes/nautilus/select_markets.py` | Picks the markets (§3) and writes `markets.json` |
| `spikes/nautilus/record_nautilus.py` | Process A |
| `spikes/nautilus/record_sdk.py`, `book.py` | Process B |
| `spikes/nautilus/record_rest.py` | Process R |
| `spikes/nautilus/fault_proxy.py` | Local proxy that cuts or freezes connections (§5) |
| `spikes/nautilus/compare.py` | Offline comparison, standard library only |
| `spikes/nautilus/tests/` | Tests for `book.py`, `compare.py` and the safety checks |

Recorded data goes to a folder given on the command line and is never
committed. The tests run with their own command, so the pmbot suite and CI need
no Nautilus install.

### Record format

One JSON object per line, with `source`, `asset_id` and `kind` (`book`, `gap`,
`connection`, `close`). Times are kept apart, never merged into one field:

| Source | Field | Meaning |
|---|---|---|
| Stream | `ts_event_ms` | Exchange time of the event |
| Stream | `ts_recv_ms` | Local time the process received it |
| REST | `rest_request_ts_ms` | Local time just before the request was sent |
| REST | `rest_receive_ts_ms` | Local time the full response arrived |
| REST | `rest_book_ts_ms` | Timestamp inside the book, `null` when absent |

A book line also holds every level down to the depth needed for $15 and at
least the best 5 levels per side. A and B write a line when that part of the book
changes, and a heartbeat every 10 s.

## 3. Markets

`select_markets.py` picks 20 open markets (40 tokens) from Gamma and freezes
the list for the run:

- at least 5 protocol V1 markets and 5 V2 markets;
- at least 5 with high 24-hour volume and 5 quiet ones;
- at least 10 whose event should end during the run, because resolutions
  cannot be tested without them;
- at least 3 neg-risk markets.

If Gamma cannot fill a group, the script says which one is short. It does not
replace it silently.

**The list is frozen once recording starts**, for every session and for the
extension. No market, V1 or V2, is added or swapped because it has not resolved
or behaves badly. A market that closes stays in the list.

## 4. Comparing a stream with a REST snapshot

The two arrive at different times, so comparing "now with now" would report
false errors. The timestamp inside a REST book cannot be the reference: it says
when the book last changed, not when it was observed. Checked on 2026-12-26
with 24 markets, polled four times:

- every book that changed between two polls got a new timestamp (46 of 46), and
  21 of the 26 unchanged ones kept the old one;
- in a single response, the timestamps were from 0.2 s to 323 s old.

Matching on it could reject a correct book when the stream started after that
moment. It could also accept a wrong one, if the stream was right then and went
wrong later. So the observation time is local. All three recorders run on one
machine and use the same clock, which removes clock offset from the match.

The rule, fixed before any data is collected:

1. A REST book was true at some moment between `rest_request_ts_ms` and
   `rest_receive_ts_ms`.
2. Take every state the stream held, by `ts_recv_ms`, from 2 s before the
   request to 2 s after the receipt. This includes the state already in force
   at the start of that window. The 2 s covers delivery delay on either side.
3. The sample **matches** if one of those states has the same best bid, best
   ask, and average price for a $15 buy and a $15 sell, each within half a tick.
   A side too thin for $15 matches when both sources call it too thin.
4. A sample is **comparable** only if the stream claimed a valid book in that
   window and the request took at most 2 s. Slow requests are counted and left
   out for both contenders. A missing stream book counts against coverage, not
   correctness.
5. A **persistent mismatch** is the same token failing two samples in a row.
   This is the dangerous case: a wrong book presented as valid.
6. A sample is **active** if the REST book differs from the token's previous
   sample. Quiet books match trivially and would hide errors in busy ones, so
   active samples are also scored on their own (§5, row 1).

The $15 is the current rehearsal `max order`. `rest_book_ts_ms` and
`ts_event_ms` are used only to diagnose: how fresh each source is, and whether
the stream ever held the state with that exchange time. The match rate with no
2 s tolerance is reported too, without a threshold.

## 5. Tests and pass criteria

Every criterion is measured for A and for B. The thresholds are engineering
judgement, not statistics, and are fixed by approving this spec.

| # | Test | Pass |
|---|---|---|
| 1 | **Correct books** | At least 99% of comparable samples match, at least 99% of the **active** ones match, and **zero** persistent mismatches |
| 2 | **Coverage** | At least 95% of samples have a valid stream book, not counting the 60 s after a forced fault |
| 3 | **Cut connection**: 10 times, `fault_proxy.py` closes the sockets | Every affected book is valid and matches REST within 60 s, without a restart |
| 4 | **Frozen connection**: 5 times, the proxy keeps the socket open but forwards nothing for 3 minutes | The process detects it and marks its books invalid within 90 s, then recovers within 60 s of traffic returning |
| 5 | **Restart**: 5 times, `kill -9` and start again | Valid books for all open markets within 120 s |
| 6 | **Resolutions** | No false result. Every single-winner result seen equals pmbot's. Enough data: at least 10 resolutions, with at least 3 V1 and 3 V2 |
| 7 | **50/50** | Replay a recorded 50/50 market. Reporting "unresolved" is acceptable; reporting a winner fails |
| 8 | **Fees** (A only) | Same rate, exponent and taker-only flag as pmbot for all 20 markets. Taker fee at prices 0.05, 0.37, 0.50 and 0.95 within $0.00001 of `match_fee` |
| 9 | **Stability** | No crash or hang. Memory after the first hour grows by less than 10% over the rest of a session |

Test 8 allows $0.00001 because pmbot rounds the fee to five decimals while
Nautilus rounds down.

Also reported, without a threshold: CPU, peak memory, install size, delay
between exchange time and receipt, lines of code we had to write and maintain
for each contender, and every workaround needed.

**Not enough data is not a pass.** Row 1 is `inconclusive` with fewer than 5,000
comparable or 1,000 active samples per contender. The run may be extended once
by up to 3 sessions, with the same rules and the same markets.

**`inconclusive` is a normal result for row 6.** An event ending during the run
does not mean Polymarket confirms its result during the run: proposal, dispute
and confirmation can take days. V1 and V2 are judged by the same rule and
reported separately, so one can be proven while the other stays inconclusive.
Two cases are recorded apart and count neither for nor against a contender:

- the market has not resolved by the end of the run;
- it resolved while the recorders were off between sessions. Whether the
  contender reports it after the next start is noted.

A result that pmbot saw while the contender was running, but that the contender
had not reported by the end of that session or 30 minutes later, whichever is
later, is a **miss** and fails the row.

## 6. Where and when it runs

| Stage | Where | Length | Purpose |
|---|---|---|---|
| **1. Wiring** | The cloud session | Up to 1 hour of recording | Scripts work; formats, comparison and fault proxy are correct. Its data never counts towards §5 |
| **2. Measurement** | The user's WSL machine | 3 sessions of about 8 hours | The pass criteria |

- Stage 1 needs `ws-subscriptions-clob.polymarket.com` on the environment's
  allowed hosts. The user approves that on its own card.
- Stage 2 starts **after the paper rehearsal is reviewed (around 2027-01-01)**.
  Both use the same machine and IP address, and a slow or rate-limited
  rehearsal cycle would be hard to explain. The evidence epoch must not start
  during stage 2 either.
- Stage 2 needs Python 3.13 beside the existing 3.12, about 300 MB for venv A
  and up to 2 GB for recordings. Recorders stop cleanly at 2 GB.
- It costs nothing: no LLM calls, no paid data, no VPS.

## 7. Safety

Each rule is checked by a test or at start-up, not left to care:

1. `record_nautilus.py` configures one data client and no execution client. A
   test fails if the spike mentions an execution client, a sandbox client or an
   order method.
2. Every recorder is launched with `env -i` and then checks the environment it
   actually received against an **allowlist**: `PATH`, `HOME`, `LANG`, `TZ`,
   `PM_BOT_HOME`, and the proxy and CA-certificate variables the cloud session
   needs. Any other name stops it. An allowlist also catches a credential
   variable nobody thought to list. The check runs again after the imports,
   because a library can load a `.env` file. Only names are ever printed.
3. `PM_BOT_HOME` is required for the two processes that import pmbot (B and R).
   It must be an empty or spike-created folder, and must not resolve, symlinks
   included, to the real `~/.polymarket-bot`. `HOME` points to a temporary
   folder as well, and no `.env` file may exist in either one or in the working
   directory.
4. Packages install from PyPI wheels with pinned hashes. No source build, no
   install script from the web.
5. No cron entry and no background service. The user starts and stops it.

## 8. Decision

Written now so that results cannot move the goalposts. "Pass" means that rows 1
to 5, 7, 8 and 9 pass where they apply, and row 6 did not fail.

Row 6 `inconclusive` does not block a decision, because pmbot keeps its own
settlement whatever happens (§9). It is written in the report as **not proven**,
per protocol, and an execution spec must close it first.

| Nautilus (A) | SDK (B) | Decision |
|---|---|---|
| Pass | Fail | Write the execution spec (§9) |
| Pass | Pass | **Keep the SDK for data.** Nautilus must then justify itself on order execution alone: write §9 only when live trading is close |
| Fail | Pass | Drop Nautilus. Use the SDK stream when pmbot needs live prices |
| Fail | Fail | Keep REST. Record why, and look again after `2.0.0` final |

Any other row still `inconclusive` for a contender after the one extension is
treated as a fail for that contender.

A pass bought with a patched or forked Nautilus counts as a fail: the reason to
use a platform is not having to maintain it.

The result is written to `docs/references/nautilus-trader.md` with version,
dates, the full table and the limits of the test. Then `spikes/nautilus/` is
deleted, whatever the result; git history keeps it.

## 9. What would come after, and what this does not prove

The spike does not test order placement, fills, partial fills, reconciliation,
restart with open orders, or wallet signing. The hourly paper runtime also does
not need a stream today, so even a perfect result changes nothing in pmbot
until live execution or faster exits are planned.

If §8 leads to an execution spec, it must cover at least: the order-intent
contract between the two processes; which side owns the truth for orders and
for P&L; the kill switch across both processes; restart with an order in an
unknown state; and where the wallet key lives, given that keys do not go on a
VPS.

Whatever happens, these stay in pmbot: market eligibility, research, net Kelly,
risk limits, epochs, the evidence plan, accounting and settlement including
50/50. Fill simulation must not change during an evidence epoch. No real money
goes through Nautilus before the evidence passes **and** `2.0.0` final is out.

## 10. Work order

Each step is one commit, tests first for `book.py`, `compare.py` and the safety
checks:

1. Market selection, REST recorder, record format, safety checks (including one
   test that the documented launch command itself passes them).
2. Comparison, tested on hand-written streams: match, late, stale, gap, thin
   side, persistent mismatch, old REST timestamp, slow request, active sample.
3. SDK recorder and book builder.
4. Nautilus recorder, fee and 50/50 checks.
5. Fault proxy, then stage 1 in the cloud session.
6. Commands for the user, stage 2, report, deletion of the spike folder.

**Stop early** if either contender asks for a credential (§1.1), or if step 4 cannot produce a valid V1 and V2 book in stage 1
without patching Nautilus. That is already the answer.
