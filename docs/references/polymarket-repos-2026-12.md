# Survey of Polymarket repositories, 2026-12-27

A review from outside listed 26 repositories and named five as worth the most time: #6,
#7, #8, #11 and #19 below, with Alphapoly (#26) added later. It was written from READMEs.
This file records what the code and documentation say about those. Files were read, nothing
was run, and nothing is taken over.

**Result: none of them goes into pmbot.** The numbers are those of that list.

| # | Repository | Commit | License | Verdict |
|---|---|---|---|---|
| 6 | [prediction-market-analysis](https://github.com/Jon-Becker/prediction-market-analysis) | `8a0beb687ac89dd7452e730a598b6dd8735b47cc` (2026-12-26) | MIT | Its reading list is worth more to pmbot than its data |
| 7 | [poly_data](https://github.com/warproxxx/poly_data) | `867a4d70fb437adeaa5e0b23cd1d1198db45441e` (2026-12-26) | GPL-3.0 | Real trades only: cannot check a paper fill |
| 8 | [prediction-market-backtesting](https://github.com/evan-kolberg/prediction-market-backtesting) | `c76e77af00ef53472a9da8f66dae7fdd2d3e5928` (2026-05-16) | MIT, parts LGPL-3.0-or-later | Careful execution notes; needs book data from vendors |
| 11 | Polymarket Paper Trader | see [its audit](polymarket-paper-trader.md) | MIT | Nothing to port |
| 19 | [Polymarket-bot](https://github.com/MrFadiAi/Polymarket-bot) | `00fcc812a20d73587f718a7ffc94f414ffd8feaa` (2026-12-14) | MIT | Old client, wrong fee formula |
| 22 | Oracle3 | see [its audit](oracle3.md) | Apache-2.0 + MIT | Already used as a check |
| 26 | Alphapoly | see [its audit](alphapoly.md) | Apache-2.0 | Not before P3 is read |

## What was found

**#6.** The Polymarket tables (`docs/SCHEMAS.md`) hold markets and `OrderFilled` events: no
spread, no book depth, no category. The indexer names the exchange contracts in use before
Polymarket's migration of 2026-04-28 (that date is from the README of #7), so trades after
it are probably missing. The 36 GB were not downloaded. The README lists papers on how
well Polymarket prices are calibrated; they were not read yet.

**#7.** Streams `OrderFilled` from the three current exchange contracts. A paper order never
reaches the chain, so no paper fill is in it. At most it shows whether others traded near
that price at that time. GPL-3.0: no code may go into pmbot.

**#8.** Replays full books with latency, queue position and fees by Polymarket's formula,
and says plainly what that cannot show (`docs/execution-modeling.md`). The books come from
PMXT archives or Telonex. Queue position does not matter to pmbot's paper orders, which
take what the book offers and never rest.

**#19.** Depends on `@polymarket/clob-client`, which the same review calls discontinued (not
checked here). `estimateTakerFee` charges a share of the notional; Polymarket charges
`shares × rate × p × (1 − p)`. Buying two legs one after the other, with a price cap, and
selling the first when the second fails is sound, but pmbot has no two-leg orders.

**The official clients (#3 to #5).** pmbot does not use them. It uses `polymarket-client`
(Polymarket/py-sdk), 0.24.0, the newest stable release on this day. 1.0.0rc1 is out: moving
to it is a change of its own, never during an evidence epoch.

**Not looked at:** #1, #2, #9, #10, #12 to #18, #20, #21, #23 to #25. Nothing is claimed about
them, good or bad.

## Suggestions that were turned down

- **Scoring a model on past markets.** The model may know the outcome from training, and a
  search today finds what was written after the event. Such a Brier score looks better than
  the model is. pmbot scores only forecasts made before the outcome.
- **Simulating 0 to 10 seconds of latency on other people's data.** Research time does not
  age the price: pmbot reads the book again before each entry. What is left is the short
  time between that read and a real order's arrival, and that can be measured (below).
- **MCP, a TypeScript service, a layer for several venues:** turned down in that review too.

## Ideas kept, not scheduled

1. **How optimistic is a paper fill?** Read the book again a few seconds after each paper
   order, and record how much of it could still be filled at that price. It changes no
   decision. To be proposed after the second rehearsal, before the evidence epoch.
2. Read the papers on Polymarket's calibration listed by #6.
