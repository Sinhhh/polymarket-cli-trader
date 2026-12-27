# P3 — Evidence plan, version 2

Status: **DRAFT of 2026-12-26, changed on 2026-12-27, not approved.** It starts nothing. Only the code of §9 was
approved (2026-12-26), none of the values of §2 and no start of an epoch. Version 1
(`p3-evidence-plan.md`) stays as it is, and no evidence epoch was started under it.
On approval the points of §11 are settled, this file stops changing, and its SHA-256
becomes the setting that starts the evidence epoch (§10).

The question: **does pmbot, frozen at one strategy version and one model, make money
after fees on paper, by more than luck explains?**

A pass allows a next step to be *discussed* (a small live test, P4). It turns nothing
on. A fail means "not shown", which is not the same as "no edge", and it says nothing
about another model.

## 0. What changed since version 1, and why

No return or P&L of the rehearsal was used for any of this, only counts and code.

| Finding | Consequence |
|---|---|
| The highest value of the paper account carries over from the rehearsal | §3: decided here |
| Polymarket's market list no longer gives a category unless it is asked for the tags. Every market reaches pmbot without one | The limit per category **never applies**, and version 1's report per category would be empty. §9 A |
| One cycle fetches 40 markets, of which 10 to 11 can be researched, in 9 to 10 events (2026-12-26) | Few new events a day: `runtime.scan_limit` 100 (§2), and a count before the start (§4) |
| Of 69 eligible markets in the top 200, 19 ask where a crypto price will be | pmbot does not see that price. §9 B |
| 16 markets and 6 refreshes a day are up to 44 searches, 1,320 in 30 days. Tavily's free plan has 1,000 credits a month | §2.1 |
| The free model failed in many runs (429) | A paid model: §2 |
| Claude Haiku 5.5 may be retired from 2027-10-07 on | A shorter time than 365 days: §4 |

## 1. What is measured

- **Independent unit:** the event (`event_id`; a market without one is its own
  event). Two positions on one event are one observation.
- **Sample:** the first 600 events the runtime entered in the evidence epoch, in order
  of their first BUY fill. Manual positions are never in it.
- **Net P&L** of a position: received from sales and settlement − paid − all fees, each
  fee once.
- **Cost:** what the entries took out of the account, BUY fees included. SELL fees
  lower the P&L and are not part of the cost.
- **Net return:** summed net P&L ÷ summed cost, over the events of the sample.

Brier score, skill against the market and results per category are reported beside it
and decide nothing.

### 1.1 Which markets the answer is about

Each scan reads the 200 open markets with the highest 24-hour volume that close within
7 days, leaves out what §9 and the gates leave out, and researches the rest **in that
order** until the day's budget is spent. In the first scan of the second rehearsal
(2026-12-27) 80 markets were eligible and 16 were researched. So a result is about
high-volume markets close to their end, not about Polymarket as a whole. This is the
largest selection in the run; the net edge orders only what was already researched.

Kept with its category at that moment: every forecast, bought or not, and through it
every entry that was filled, refused or skipped, with the reason. `backtest --mode
forecast` scores all researched markets, so the forecasts can be judged apart from the
choice of what to buy. Of eligible markets that were not researched only counts are
kept. They have no forecast and are never scored.

### 1.2 Three groups, to describe and not to decide

Sports stays in, with no limit of its own beyond the 8 places every category has (§2).
It was 66% of the eligible markets of that first scan, so it will be a large part of
the answer. That is no reason to expect an edge there, nor a reason against it.

| Group | Categories (§9) |
|---|---|
| Sports | Sports |
| News | Geopolitics, Politics, World |
| Other | Crypto, Economy, Finance, Tech, Science, Weather, Culture, Other |

- The groups are fixed here, before any result. The category is the one recorded when
  the market was researched or bought, and is never changed after the outcome.
- The read prints net P&L and cost per category; a group is their sum. An event with
  positions in two categories counts in both, so event counts are not added up.
- **No group passes or fails.** A group is too small for that. Chance that the interval
  alone is above 0, with a true net edge of 5pp (made-up bets, the functions of
  `p3_sample_size.py`): 65% with 600 events, 47% with 400, 24% with 200, 13% with 100.
  Looking at three groups also makes it likelier that one looks good by luck.
- The holdout is not read per group.
- A group that looks good or bad is an idea for a **new** epoch with its own plan. It
  changes nothing in this one.

## 2. Settings of the epoch

Set before the start, and not changed after. What is not listed keeps its default.

| Setting | Default | Plan | Why |
|---|---|---|---|
| `model` | — | `claude-haiku-5-5` | §2.1 |
| `research.search` | provider | tavily | No price per search from Anthropic |
| `research.tavily_depth` | advanced | basic | 1 credit a search instead of 2 |
| `research.effort` | high | high | Unchanged |
| `research.daily_limit` | 50 | 16 | §2.1 |
| `autonomy.max_held_refreshes_per_day` | 6 | 6 | Exits need a recent report |
| `research.max_llm_calls_per_day` | 250 | 100 | A cap against a fault |
| `research.max_web_searches_per_day` | 400 | 150 | Same |
| `runtime.scan_limit` | 20 | **100** | More events to choose from; it costs no research |
| `runtime.closing_within_days` | 30 | 7 | Money is tied up for less time |
| `paper.bankroll` | 1000 | 1500 | As in version 1 |
| `mandate.max_notional_per_order` | 100 | 15 | 1% of the bankroll, a little more of the equity at the start (reported): larger orders reach the 20% limit even with a real edge |
| `risk.max_positions`, `autonomy.max_open_positions` | 10 | 30 | More events at once |
| `risk.max_per_category` | 3 | 8 | It starts to work with §9 A |
| `autonomy.max_entries_per_day` | 5 | 10 | Same |
| `runtime.active_hours` | unset | unset | One cycle every hour, day and night (systemd timer, minute 7) |

- 30 orders of $15 are $450, inside `mandate.max_total_exposure` (500).
- `mandate.max_daily_loss` stays at 50: after a day's realized loss of $50 no new
  position is opened until the next UTC day. That is about four lost positions more
  than won ones, so it will happen, and it only costs time.
- Live trading stays off during the epoch.
- A pass holds for $15 orders only.
- **Around the clock does not mean research around the clock.** The 16 markets a day are
  likely to be spent in the first cycles after 00:00 UTC, because one scan finds more than
  that. Later cycles still settle, review, exit and enter on reports that are fresh.
  Markets that come up during the day wait until the next one. Spreading the budget over
  the day would be a code change; whether it is needed is point 10 of §11.

### 2.1 Model and money

| | Haiku 5.5 | Sonnet 5.6 |
|---|---|---|
| Price per million tokens, in / out | $0.10 / $0.50 | $2 / $10 |
| One research run | about $0.0026 | about $0.052, at equal tokens |
| 22 runs a day, 30 days | about $1.7 | about $34 |

Prices read on 2026-12-26 at platform.claude.com. The tokens are the average of the
first 16 runs with Haiku on 2026-12-27: 7,427 in and 3,685 out. That is one cycle; the
rest of the second rehearsal (§10) replaces it (`research_usage`). Sonnet was not
measured.

**The epoch answers the question for the model it runs with.** Haiku is chosen for its
price. Nothing shows that it forecasts better than the market, or worse. If only a
stronger model would be used later, the epoch should run with that one.

**Tavily.** At most 44 searches a day do not fit into 1,000 free credits a month. When
the credits are used up research stops, and with it the entries. Two ways:

- keep 16 markets and allow Tavily to bill what goes over, at most about 320 credits a
  month (its price is to be checked in the Tavily account);
- or 10 markets a day: 32 searches, 960 a month, free, and fewer entries.

## 3. The start: account and high-water mark

1. **The mark starts again with an evidence epoch,** at the account's equity at that
   moment, not at $1,500. Equity is cash plus what the bids would pay after fees;
   with nothing open it is the cash. The day's loss is measured anew too. Both happen
   in the transaction that starts the epoch, or not at all.
2. **No position is open at the start.** Stop entries with `pmbot kill`, let positions
   settle or sell them, then start. What that costs lowers the equity before the mark
   is set, so it does not count.
3. The report gives the equity, the cash and the number of open positions at the
   start, and the $15 as a share of that equity.
4. A second evidence epoch, after a void one, starts the same way.
5. **Nobody trades by hand on paper during the epoch,** sells included. pmbot refuses
   it: such a trade would change the equity and the drawdown the epoch is judged by.
   In an emergency, turning autonomy off ends the epoch as void, and then selling
   works again.

Why not carry it over? The limit should judge the epoch, not the test before it. The
effect is small for a small drawdown and grows with it (`p3_carried_drawdown.py`,
made-up bets; chance to pass, in brackets the chance that the limit stops the run):

| Drawdown at the start | No edge | 3pp true net edge | 5pp | 8pp |
|---|---|---|---|---|
| 0% | 0.7% (85%) | 14% (43%) | 44% (18%) | 86% (4%) |
| 5% | 0.5% (87%) | 14% (46%) | 44% (20%) | 86% (5%) |
| 8% | 0.2% (89%) | 14% (46%) | 42% (23%) | 86% (6%) |
| 12% | 0.4% (90%) | 13% (56%) | 39% (31%) | 80% (12%) |

Differences of one or two points are noise of the simulation. Starting again does not
make a pass without an edge likelier in any way it can show.

The simulation values open positions at cost. pmbot values them at the bids, so its
drawdown is a little larger: with $450 open and 4% of spread and fees, about 1 point.

## 4. How much, and for how long

- **At least 600 events and at least 90 days**, whichever comes later.
- **At most 365 days.** With fewer than 600 events by then: "not enough data", which
  counts as not passed.
- **The model sets a nearer limit.** Anthropic promises Haiku 5.5 until 2027-10-07. A
  start in mid-January leaves about 265 days, and a retired model makes the epoch void.
  600 events in 265 days are **2.3 a day**.

**Go or no-go.** The second rehearsal runs at least **7 days** (weekdays and weekends
have different markets) and counts the events entered. Only this count decides, never
the P&L:

| Events entered a day | Then |
|---|---|
| 2.5 or more | Start |
| Less | Do not start. Change the scan, the research budget or the hours, and count for 7 days again |

7 days at 2.5 are about 18 events, give or take 4, so the count is rough. The scan of
2026-12-26 is one moment, near the end of a year, when many markets close.

Chance to pass with 600 events (`p3_sample_size.py`): 1% without an edge, 13% with a
true net edge of 3pp, 44% with 5pp, 87% with 8pp. **A real edge of 5pp is missed more
often than found.**

## 5. The one read

`pmbot evidence --read`, once.

- **Cut-off:** the end of the first UTC day on which 90 days have passed and no event of
  the sample has an open position; at the latest the end of the 45th day after the
  600th event was entered.
- **Still open at that latest cut-off:** the ledger is taken as it stood at that moment.
  What was sold before it counts at its proceeds, the rest at 0. A sale or settlement at
  or after the cut-off does not count.
- Everything is counted as it stood at the cut-off, whenever the command is run.
- **Interval:** bootstrap over events, 10,000 draws, percentile method, seed 0, 96%.

It passes when **all** of these hold:

1. the lower end of the interval of net return on the main sample is above 0;
2. net return on the main sample is at least **3%**;
3. the drawdown stayed below **20%** in every paper snapshot from the start of the epoch
   to the cut-off, measured as in §3;
4. net return on the holdout is above 0.

Until then `run --status` shows P&L to spot faults ("monitoring, not a read"), and
`pmbot evidence` shows counts and dates only. Nobody stops, extends or changes the run
because of either.

**The snapshot.** The read works on one copy of the database. After a crash at any step
it goes on with that copy. If the ledger does not add up, the read is refused, recorded
and not used up. After a repair from recorded data a new copy is made with **the same
cut-off**, and the result names the refusal.

## 6. The holdout

- An event belongs to it when SHA-256 of its event id (the market id when there is
  none), as text, read as a whole number, divides by 5. About 120 of 600.
- It is opened once, and only when conditions 1 to 3 hold. Otherwise no figure of it is
  shown or stored in the result.
- It checks for a result that comes from a few events. It is not a second proof.

## 7. How awkward events are counted

| Case | Counted as |
|---|---|
| Split (50/50) | At its payout, $0.50 a share |
| Several positions on one event | One event, amounts summed |
| A later position on a sample event | Belongs to it, up to the cut-off |
| Sold before the result | Done: no position of the event is open |
| Related events (same match day, same election) | Separate. The largest category's share is reported |
| Open at the cut-off | What was sold at its proceeds, the rest at 0. Also reported without them |
| Fee unknown, or an open anomaly of the position, its order or its market | Minus the whole cost, if it cannot be repaired from recorded data before the read |
| An anomaly that belongs to no position | The read is refused; decided under §8 |
| Decided on, but not filled | Not in the sample. Counted and reported |
| A manual paper order in the epoch | Refused by pmbot. If one is there all the same, it is counted and reported |
| Days without a run | Allowed. Counted and reported |

Nothing is left out for any other reason.

## 8. Stopping early

Only for safety, never because of a good or a bad result:

- the drawdown limit is reached: **not passed**, final;
- a ledger anomaly that cannot be repaired, or a bug that changes decisions: **void**,
  not read. A new epoch starts at zero after the fix;
- a changed guarded setting, model, prompt or strategy version: void by itself;
- the model is retired before the cut-off: void.

A changed research budget (`research.daily_limit`, the call and search caps,
`runtime.scan_limit`, `runtime.closing_within_days`) ends nothing, but it is recorded
and reported. At most two evidence epochs are started under this plan. The result names
every one, void ones included.

## 9. What has to be built first

All of it before the second rehearsal, so that this runs what the epoch will run.
Approved in principle on 2026-12-26 and built in 0.11.9.

| | Change | Effect |
|---|---|---|
| A | Ask Polymarket for the tags and derive one broad category from a fixed list (Sports, Politics, Geopolitics, Crypto, …; otherwise "Other") | The limit per category applies, and results per category mean something |
| B | Leave out markets tagged `Crypto Prices` in the scan and in entries | No forecast where the deciding number is missing |
| C | The high-water mark and the day's loss start again with an evidence epoch | §3 |
| D | The read reports the equity and the open positions at the start | §3 |
| E | No manual paper order during an evidence epoch | §3 |

How A and B are read from the tags (`polymarket/categories.py`):

- Every read of a market asks for its tags. Whole tags count, never a word inside one.
- With tags of several categories the first of this list counts: Sports (also Esports,
  NFL, …), Crypto, Economy, Finance (also Business), Geopolitics, Politics (also
  Elections), Tech (also AI), Science, Weather, Culture, World. Otherwise `Other`, which
  has the same limit. On 2,500 open markets of 2026-12-26 none was without tags.
- A crypto price market has the tag `Crypto Prices`, or `Crypto` together with a tag of
  the price series (`Hit Price`, `Up or Down`, `Multi Strikes`, `Recurring`, `Price
  Milestone`, `Price Comparison`) in case the first is dropped or renamed. Of the 2,500
  markets 223 had the first tag. The second rule alone finds all of them, and none of
  the 43 other crypto markets. If all these tags changed at once, nothing would tell.
- No tags, or one that cannot be read: not researched and not bought. The cycle warns.
- The tags are read again right before each BUY, and checked and counted once more in
  the transaction that books it.

What this does to the numbers: of 63 markets closing within 7 days that could be
researched (one moment, 2026-12-26), 17 ask for a crypto price. Of the 46 left, 29 are
Sports and 11 Geopolitics. With 8 places per category the two are full at 16 positions,
so the limit can slow the epoch down. The second rehearsal counts how often it does.

A and B change which positions are opened, so the strategy becomes **v4.1** and
a new replay file is made (`tests/data/replay_v4_1.json`). The old one stays as it is:
on its inputs v4.1 decides exactly as v4.0 did.

B is decided because of what the model cannot see, not because of a result. The other
way is to give it the live price. That is a new kind of evidence for the forecast and a
larger change; it can come after this epoch.

## 10. Before the start

1. The first rehearsal is reviewed around 2027-01-01: stability only.
2. §9 is built, reviewed and released (0.11.9). Only after step 1 it is installed, with
   the settings of §2 as a trial. That approves none of them. No
   `autonomy.evidence_plan` yet.
   *Changed on 2026-12-27:* the second rehearsal did not wait for step 1. It runs on a
   server with a new paper account of its own (0.13.1, the settings of §2). The first one
   was stopped by the user the same day and reviewed then, for stability only: 16 cycles,
   14 ok and 2 partial, no crash and no anomaly shown. The last two were
   partial: its checkout had been updated to a version without the free model it was set
   to, so one held market could not be researched, and its exit waited as designed. The
   clock of that computer was also 54 s ahead. Under three days, daytime only, on 0.11.6
   for most of it: it does not replace any of the 7 days of step 3.
3. **Second rehearsal, at least 7 days:** no anomaly, no unexplained refusal, the count
   of §4, the measured cost of a run, the Tavily credits used, how many entries the
   category limit refused, and at which hours research and entries happened. Counts only:
   no return, P&L or score, of a group or of the whole, decides anything here.
4. Model, research budget and the other open points of §11 are decided with the figures
   of step 3, and this plan is approved as a whole. Its hash goes into the plan table
   (`PLANS`) with a small release.
5. No position is open (§3).
6. `pmbot config autonomy.evidence_plan <hash>`; the epoch starts at the next cycle.

## 11. Decisions to approve

The code for 1, 2, 5, 6 and 6a was approved on 2026-12-26. The direction of 9 was chosen
by the user on 2026-12-27. The values, and every other point, wait for the second
rehearsal.

| # | Decision | Proposal | Alternative |
|---|---|---|---|
| 1 | High-water mark | Starts again, at the equity then | Carries over: no code, but the rehearsal's losses count |
| 2 | Open positions at the start | None | Allowed: their losses count towards the limit and they take places |
| 3 | Model | Haiku 5.5 | Sonnet 5.6: about 20 times the price |
| 4 | Markets a day | 16, Tavily may bill what goes over | 10: free, slower |
| 5 | Crypto price markets | Left out | Kept: more events, forecasts without the price |
| 6 | Categories | From the tags, limit 8 | Left as it is: no limit on one kind of market |
| 6a | Manual paper orders in the epoch | Refused | Allowed, with the epoch's equity kept apart: more code, and a second account to explain |
| 7 | Go or no-go | 2.5 events a day over 7 days | 1.7 a day: 365 days, past the date Haiku is promised for |
| 8 | Conditions, sample, interval, holdout | As in version 1 | — |
| 9 | Sports | Stays in, limit 8 like the others; three groups that only describe (§1.2) | A lower limit, or left out: fewer events, a longer epoch, and an answer about something else |
| 10 | The day's research budget | Spent as markets come, from 00:00 UTC | Spread over the day: a code change, before the start |
