# Polymarket Agent Skills

- Upstream: <https://github.com/Polymarket/agent-skills>
- Commit audited: `91ee44ae113e958affd20cd505c6e9d9d6100e0b` (2026-02-19)
- License: **none found** (no LICENSE file, no license statement in the README)
- Language / size: Markdown only, 9 files, about 1,850 lines; no code

## What it actually is

An agent skill describing the Polymarket CLOB for coding agents. It has these files:
- `SKILL.md`
- `authentication.md` (L1/L2 auth, signature types EOA / POLY_PROXY / Safe, funder address)
- `order-patterns.md`
- `market-data.md`
- `websocket.md`
- `ctf-operations.md` (split / merge / redeem)
- `gasless.md` (builder relayer)
- `bridge.md` (deposits and withdrawals)

Every example uses the **previous SDKs**: `py-clob-client` and
`@polymarket/clob-client`. Collateral is **USDC.e**.

pmbot uses the unified **`polymarket-client`** SDK (0.24.x, `SecureClient`)
and **pUSD** allowances (`polymarket/trading.py`). The method names, auth flow
and collateral in this repository therefore do not match pmbot's code.

## What pmbot already has

| Topic | pmbot |
|---|---|
| Auth, signature types, funder | `polymarket/trading.py` (`secure_client`, `account_wallet`), `POLYMARKET_WALLET` |
| Orders, cancel, open orders | `polymarket/trading.py`; lifecycle in `trading/orders.py`, `trading/ledger.py` |
| Order read-back and trades | `trading/reconcile.py` (`get_order`, `list_account_trades`) |
| Market data, books, tick and neg-risk metadata | `polymarket/public.py`, `polymarket/normalize.py`, `PmMarket` |
| WebSocket | none (`watch` polls) |
| CTF split / merge / redeem | none (redeemable positions are reported by `sync`, not redeemed) |
| Gasless / relayer, bridge | none |

## Gaps it can help close

- A checklist of exchange behaviours to verify in pmbot's adapter, such as
  order states, cancel semantics and the `fee_rate_bps` field on trades
  (`websocket.md` lists it).
- Background for future CTF redeem support.

## 1. What to learn

Exchange concepts that do not depend on the SDK: signature types and funder,
order types (GTC / GTD / FOK / FAK), order states, the neg-risk model, CTF
operations. Each fact is re-checked against `polymarket-client` before pmbot
code relies on it.

## 2. What to implement (and where)

Nothing directly. In v0.5 the fee work is checked against the SDK, not against
this repository (it has no trading-fee section). Redeem support, if wanted
later, goes in `polymarket/trading.py` on top of the SDK.

## 3. What to document

No copy into `.claude/skills`. The text targets another SDK, so it would teach
the operating agent wrong calls. Exchange facts that pmbot developers need,
once verified against `polymarket-client`, go in `AGENTS.md` or
`docs/architecture/`, in our own words.

## 4. What not to import

- Any code sample (old SDK, USDC.e).
- Gasless relayer and bridge flows: out of scope for a CLI that trades from one
  wallet.
- WebSocket: excluded from the current phase. `watch` polls.
- A second SDK: pmbot keeps `polymarket-client` only.

## 5. License and attribution

No license: the text is all rights reserved by default. Do not copy it; link
to it and summarise in our own words.

## 6. Already available in pmbot or its dependencies?

Mostly yes. `polymarket-client` covers auth, orders, order read-back, trades,
market metadata (`MarketInfo.fee_info`, tick size, neg-risk) and Gamma
`fee_schedule`.

## Acceptance

Not integrated as code. Done when every exchange fact pmbot relies on cites the
SDK or the exchange's API, not this repository.
