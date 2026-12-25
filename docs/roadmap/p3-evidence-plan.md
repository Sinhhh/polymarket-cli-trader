# P3 — Evidence plan

Status: **approved on 2026-12-25.** Nothing recorded so far counts as evidence.
This file does not change any more: its SHA-256 is the setting that starts
the evidence epoch (§9), so any edit ends that epoch.

The question: **does pmbot, frozen at strategy v4.0, make money after fees on
paper, by more than luck explains?**

A pass allows a next step to be *discussed* (a small live test, P4). It turns
nothing on. A fail means "not shown", which is not the same as "no edge" (§4).

## 1. What is measured

- **Independent unit:** the event (`event_id`; a market without one is its own
  event). Two positions on one event are one observation.
- **Estimand:** net return, the summed net P&L of the runtime's positions divided
  by their summed cost, over the events of the sample.
- Net P&L is after fees on both sides, as the ledger books it: exits at the price
  sold, everything else at the settlement payout.
- **The sample** is the first 600 events the runtime entered in the evidence
  epoch, in order of their first BUY fill. It is fixed by entry order, so events
  that happen to resolve quickly are not favoured.

Other figures (Brier, skill against the market, results per category) are reported
beside it and decide nothing.

## 2. Settings of the epoch

Today's sizing cannot finish this measurement. An order may cost 10% of the
bankroll, and with bets of that size the 20% drawdown limit stops the run almost
every time, **even when the edge is real** (§4). The limit stays; the orders get
smaller. Set before the epoch starts, and not changed after:

| Setting | Today | Plan | Why |
|---|---|---|---|
| `paper.bankroll` | 1000 | 1500 | A new paper account, with its own high-water mark |
| `mandate.max_notional_per_order` | 100 | 15 | 1% of the bankroll |
| `risk.max_positions` | 10 | 30 | More events at once: time (§3) |
| `autonomy.max_open_positions` | 10 | 30 | Same |
| `risk.max_per_category` | 3 | 8 | 3 would hold 30 positions back |
| `autonomy.max_entries_per_day` | 5 | 10 | Same |
| `runtime.closing_within_days` | 30 | 7 | Money is tied up for less time |

30 orders of $15 are $450, inside `mandate.max_total_exposure` (500). Every other
setting keeps its default. The mandate and risk settings also apply to live
orders: live trading stays off during the epoch.

$15 orders say little about slippage on larger ones. A pass therefore holds for
small orders only.

## 3. How much, and for how long

- **At least 600 events and at least 90 days**, whichever comes later.
- **At most 365 days.** With fewer than 600 events by then, the result is "not
  enough data", which counts as not passed.

Time depends on how long a position is held. With 30 open events, roughly:

| Average holding time | Events a day | Days for 600 |
|---|---|---|
| 3 days | 10 | 60, so the 90-day minimum applies |
| 5 days | 6 | 100 |
| 10 days | 3 | 200 |

This assumes the scan finds enough entries, which nobody has measured yet. **The
two-day rehearsal gives the first real count.** If it points to more than a year,
this plan is changed and approved again before the start, never after it. Two days are few, so a
longer rehearsal is better if the count is close.

## 4. The calculation behind 600

`python docs/roadmap/p3_sample_size.py` simulates §2 and §5 on made-up bets; its
assumptions are at the top of the file. No recorded pmbot result goes in.

Chance to pass, and in brackets the chance that the drawdown limit stops the run:

| Events | No edge | 3pp true net edge | 5pp | 8pp |
|---|---|---|---|---|
| Today's order size, 600 | 0% (100%) | 0% (100%) | 1% (99%) | 6% (93%) |
| Plan, 300 | 1% (65%) | 7% (30%) | 20% (13%) | 59% (3%) |
| **Plan, 600** | **1% (84%)** | **13% (45%)** | **44% (20%)** | **87% (3%)** |
| Plan, 900 | 1% (93%) | 20% (51%) | 60% (20%) | 94% (3%) |

What this means:

- A pass is hard to get by luck: about 1 in 100 without an edge.
- **A real edge of 5pp is missed more often than found.** Only a large edge, about
  8pp after fees, is likely to be seen. 900 events help, at half as much time again.

## 5. The read

There is **one** read, so no error has to be split over several looks.

- **Date:** the first day on which the minimum period is over and every event of
  the sample has resolved, but no later than 45 days after the 600th entry.
- **Interval:** bootstrap over events (whole events drawn with replacement),
  10,000 draws, percentile method, fixed seed 0, **96%** instead of 95%. The extra
  point allows for the slightly narrow intervals measured in v0.11.1 §8.1 (93.8%
  coverage where 95% was asked).

It passes when **all** of these hold:

1. the lower end of the interval of net return on the main sample is above 0;
2. net return on the main sample is at least **3%**;
3. the drawdown limit (20%, `risk.max_drawdown`) never stopped the epoch;
4. net return on the holdout is above 0.

Until then `run --status` shows P&L to spot faults ("monitoring, not a read").
Nobody stops, extends or changes the run because of it.

## 6. The holdout

- An event belongs to the holdout when SHA-256 of its event id, read as a whole
  number, divides by 5. That is about 120 of the 600, and nobody picks them.
- The read opens it **once**, and only when conditions 1 to 3 hold.
- It is a check for a result that comes from a few events, not a second proof: 120
  events are too few for that.

## 7. How awkward events are counted

| Case | Counted as |
|---|---|
| Split (50/50) | At its payout, $0.50 a share |
| Several positions on one event | One event, amounts summed |
| Related events (same match day, same election) | Separate. The largest category's share of the result is reported |
| Not resolved by the read date | A total loss. Reported, with the result without them |
| Fee unknown, or an open ledger anomaly | A total loss if it cannot be repaired from recorded data before the read |
| Manual positions | Never in the sample |
| Decided on, but not filled | Not in the sample. Counted and reported |
| Days without a run | Allowed. Counted and reported |

Nothing is left out for any other reason.

## 8. Stopping early

Only for safety, never because of a good or a bad result:

- the drawdown limit is reached: the epoch ends as **not passed**;
- a ledger anomaly or a bug that changes decisions: the epoch ends **void**. It is
  not read, and a new one starts at zero after the fix;
- a changed guarded setting, model, prompt or strategy version starts a new epoch
  by itself; the old one is void.

If the provider retires the model, the epoch is void too. A changed research
budget ends nothing, but pmbot records it and the read reports it.

At most two evidence epochs are started under this plan. The result names every one
that was started, void ones included.

## 9. Before the start

1. 0.11.3 is installed and `pmbot run --status` shows no anomaly.
2. The rehearsal ran with the settings of §2: at least two days, no anomaly, no
   unexplained refusal, and an entry count that fits §3.
3. This plan is approved (done), and approved again if the rehearsal changed it.
4. The hash is set, which starts the evidence epoch at the next cycle:

```bash
pmbot config autonomy.evidence_plan "$(sha256sum docs/roadmap/p3-evidence-plan.md | cut -d' ' -f1)"
```

The command that does the read does not exist yet. It is written and tested on
made-up data before the read date, and it changes no decision, so the epoch goes on
while it is built.

## 10. Decisions approved

| # | Decision | Approved | Alternative |
|---|---|---|---|
| 1 | Order size | 1% of the bankroll | Keep 10%: the drawdown limit ends the run almost every time |
| 2 | Events | 600 | 900: finds a 5pp edge 60% of the time instead of 44% |
| 3 | Reads | One, at the end | An early look: costs error and rarely ends sooner |
| 4 | Minimum net return | 3% | 0%: a pass could be too small to matter |
| 5 | Unresolved events | Total loss | Wait longer: no fixed read date |
| 6 | Closing within | 7 days | 30: more markets to choose from, much slower |
