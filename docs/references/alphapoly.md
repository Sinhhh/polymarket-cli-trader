# Alphapoly

- Upstream: <https://github.com/chainstacklabs/polymarket-alpha-bot>
- Commit audited: `47189cec22ee640058c1ab931d9cc4bf1db3c9a4` (2026-12-11)
- License: Apache-2.0
- Language / size: Python backend (about 21,000 lines with tests), web frontend
- Read, not run: `steps/hedge_checks.py`, `steps/portfolios.py`, `portfolio_metrics.py`,
  `fees.py` and `trading/executor.py`, and parts of `steps/validate.py` and
  `steps/implications.py`. Not read: positions, wallet, server, frontend.

## What it actually is

A search for pairs of markets where A implies B. NO on A and YES on B then pay at least
$1, so a pair that costs less than $1 after fees is a cover. One LLM call proposes
relations between events, a second validates pairs of markets, Python prices them.

- **The validator does not see the resolution rules.** `format_pair_for_validation` sends
  the two questions, positions, brackets, dates and the stated relation. The market
  description is used only to find a date.
- **0.98 is a constant** (`NECESSARY_PROBABILITY`), given to every accepted relation. It
  is not a measured precision.
- **Ranking uses the ask and a liquidity figure**, one share per leg, not a walk of the
  book for a size.
- **Buying is a split.** It mints YES and NO and sells the unwanted side. A leg counts as
  a success once the split went through, even if that sale failed.
- The payout floor of $1 has an exception: with A settled 50-50 and B at NO, the pair
  pays $0.50.

## What pmbot already has

Structural relations only (`arb/relations.py`), priced on the depth of the real books with
the one fee model (`arb/baskets.py`), and their persistence (`arb-report`).

## Gaps it can help close

None now. Relations across events are a different strategy, with its own evidence epoch.

## 1. What to learn

- `hedge_checks.py`: a check without an LLM. For two questions about the same number it
  looks for a value at which both legs lose, and skips what it cannot parse.
- The prompt asks for one outcome where both legs lose, instead of asking for agreement.

## 2. What to implement (and where)

Nothing before P3 has been read. Afterwards, only if a measurement finds pairs below $1:
read-only, in `arb/`, both rules compared word for word, reported as unverified
hypotheses (roadmap v0.7 §2).

**Measured on 2026-12-27**, read-only, through pmbot's own client: date ladders within one
event ("by June" implies "by December"), the simplest relation of this kind. Questions
were grouped by their text without the date, and priced at the listed best bid and ask.

| 2,000 open events with the most 24-hour volume | |
|---|---|
| Ladders | 228 |
| Pairs | 853 |
| Pairs below $1, before fees | 0 |
| Best pair after fees | −0.75 cents a share |

One moment and one kind of relation. It says nothing about relations across events, where
the rules differ more and an LLM is likelier to be wrong.

## 3. What to document

Nothing.

## 4. What not to import

- Wallet, relayer, split and live execution; dashboard and server.
- An LLM verdict as proof of a relation, or two models agreeing as two proofs.
- Its sell orders carry the maintainer's builder code unless that is turned off, and
  attributed trades are public with the wallet address (its README).

## 5. License and attribution

Apache-2.0: copying needs the license text and a notice of changes. Nothing is copied.

## 6. Already available in pmbot or its dependencies?

Partly: fees, book walk, structural baskets, persistence. Relations across events are not.

## Acceptance

None planned.
