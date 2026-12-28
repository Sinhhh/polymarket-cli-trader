# Changes before the evidence epoch (P3)

Status: **draft of 2026-12-28, not approved.** Nothing here is built. The decisions
needed are in §8.

Four changes were proposed: honest paper fills, research spread over the day, no crowd
prices in the search text, and a record of what the model read. Reading the code changed
two of them.

| | Proposal | Result |
|---|---|---|
| 1 | Cut crowd prices out of the search text | **Build**, before the epoch (§3) |
| 2 | Measure how optimistic a paper fill is | **Build**, decides nothing (§4) |
| 3 | Spread the research budget over the day | **Do not build now.** Done simply, it would make P3 worse (§5) |
| 4 | Store the text the model read | **Mostly there already.** Add the market's own text (§6) |

## 1. Why before the epoch

The evidence epoch lasts at least 90 days and is void if the model, a prompt, the search
or a guarded setting changes. What changes a forecast has to be finished first.

| Change | Ends an epoch? | Must come first? |
|---|---|---|
| 1 Search text | Yes: `search_hash` changes | **Yes** |
| 2 Fill check | No: no decision, setting or prompt changes | No, but every fill before it goes unmeasured |
| 3 Spread | No, but it changes which markets are looked at | Yes, if at all |
| 4 Market text | No | No, but it cannot be added to old reports |

## 2. Limits

- No probability, size, fee, gate or risk limit changes. `STRATEGY_VERSION` stays v4.1,
  and the replay files are neither written nor regenerated.
- No new setting, no database migration (schema v13), no new command and no new flag.
- No return or P&L of the rehearsal is used to decide anything here.

## 3. Crowd prices in the search text

**Today.** The researcher is never told the market's price. With Tavily, pmbot leaves out
a result by its site, by the market's slug in its address, or by a price in its
**title**. The text is not checked, and the model reads its first 1,200 characters. An
article that says "Kalshi has this at 18%" in its second sentence goes in.

One guard exists after the fact: when the **answer** mentions such a price, the size is
reduced. It cannot see a price that the model used and did not mention.

**Change.** In `gather`, sentences that carry a crowd price are cut from each result's
text, before the 1,200 characters are taken. A result with no text left is dropped.

A sentence is cut when one of these holds:

| Rule | Example that is cut |
|---|---|
| Today's rule for titles: a market or bookmaker with a price, or words such as "betting odds" | "Kalshi has it at 18%." |
| New: American odds, signed numbers of three or more digits, as a pair or with a betting word | "Lakers -150, Celtics +130" |
| New: fractional or decimal odds with a betting word (odds, favourite, underdog, to win) | "Arsenal are 5/1 to win", "favourites at 2.40" |
| New: a point spread or total with a betting word or in brackets | "Lakers (-6.5) host Celtics, over/under 221.5" |

The new rows matter because sports was 66% of the eligible markets in the first scan of
the second rehearsal. Today's rule misses all three of these examples (tried on
2026-12-28).

- **Sentences, not whole results.** One line about odds is common in a sports report. The
  line-up and the injuries around it are what the forecast needs.
- **The new rules apply to search text only.** The check of the model's answer keeps its
  rule, because that one changes sizes. So the two must be separate functions.
- `search_hash` covers the new function and its patterns.
- The number of sentences cut and of results dropped is stored with the report and in the
  forecast event, so an over-eager rule shows.

**What stays.** Expert forecasts and polls ("a poll gives 62%") are evidence, not a crowd
price. "Traders see a 62% chance of a cut" and CME FedWatch are market prices without a
venue's name: they are **not** cut, and this is a known gap. A price in words ("heavy
favourites") stays too. The filter lowers the leak; it does not end it. It does not touch
Claude's own web search, whose page text pmbot cannot read. The epoch uses Tavily.

**Risk.** A sentence with a real fact and a price is lost, and a wrong match costs
evidence. The count in §7 says how much text this is about.

## 4. How optimistic a paper fill is

**Today.** A paper order takes what the book shows, at once. A real order arrives later
and may find less.

**Change.** After each paper fill of the runtime, at the end of the exits step and of the
entries step, pmbot reads that book once more, no sooner than 5 seconds after the fill. It
records a `FILL_CHECK` event:

- the order, and the seconds that really passed;
- how many of the filled shares could still be had within the order's bound, and at what
  average price;
- the best bid and ask then, and the book's own timestamp.

A failed read is recorded as failed, is not repeated, and never fails the step. A cycle
opens at most 2 positions, so the wait is a few seconds a cycle.

`pmbot execution --paper` shows, for the checked fills: how many, the share still
fillable, and the average price difference in cents. Nothing else reads the event.

**What it does not show.**

- Paper takes nothing from the real book, so the shares pmbot "bought" are still there.
  The check shows how far the book moves, not the effect of pmbot's own order.
- The 5 seconds are an assumption, not a measured delay of a real order.
- It does not show whether pmbot's fills are the ones better informed traders leave.

**Use.** Reported beside the P3 result; it is no pass condition. Its place is the live
plan, which must fix how much worse than paper live may be (v0.12 §10).

Turned down: making paper fills worse by a fixed amount. The amount would be a guess, and
every result would depend on it.

## 5. Research spread over the day: not now

**The worry.** The 16 markets a day are likely to be spent soon after 00:00 UTC, so
markets that come up later wait a day.

**What the code does.** Each scan goes through the markets by volume. A market whose
report has expired (after 6 hours, or 1 hour when it closes within a day) is researched
again **in its old place in that order**. While the whole budget goes in one or two
cycles, that does no harm. Released bit by bit, the budget would go to the same top
markets again and again (`p3_research_spread.py`, 80 eligible markets, made-up list):

| A day's 16 runs | Different markets, report lives 6 h | 1 h |
|---|---|---|
| As they come (today) | 16 | 16 |
| Spread over the day | **4** | **1** |
| Spread, new markets first | 16 | 16 |

P3 needs 2.5 new **events** a day, so a simple spread could end it before it starts. The
third row works, but it is a second change of the selection: which markets come first.

**Proposal.** Keep it as it is. This also answers point 10 of the P3 plan's §11. Look at
it again only if the rehearsal's counts show that entries miss the 2.5 a day **and** that
the hours are the reason. Then build the third row, never the second.

## 6. What the model read

**Correction.** The proposal said that this text is not stored. It is, for the search:
`research_evidence` keeps up to 2,000 characters of every result, in the order given, and
the model reads the first 1,200. The raw answer, the model and the prompt's hash are
stored too.

**Missing:** the market's own text. The question is kept, the **resolution criteria** are
not, and Polymarket can add a clarification later. Then nobody can tell whether a wrong
forecast misread the rules or read other rules.

**Change.** The forecast event gets the fields the researcher was given: question, event
title, outcome label, criteria, category, end date, resolution source and the date used as
"today". With the stored results and the code of that version, the prompt can be built
again. After §3 the stored text is the text after the cut, which is what the model read.

The cut sentences themselves are not stored, only their number.

## 7. A count before anything is built

`pre_p3_counts.py` opens the rehearsal's database read-only and prints counts only: how
much of the search text carries a crowd price under **today's** rule, how many markets
and events were researched, and at which hours research and entries happened. It prints no
price, no return and no market name. It changes nothing on the server.

It can only undercount for §3, because the new rules are not in it. It decides nothing by
itself, with one exception: if today's rule alone would leave **more than 20%** of the
results without any text, §3 is looked at again before it is built.

## 8. Decisions

| | Question | Proposal | Alternative |
|---|---|---|---|
| A | Cut sentences or drop whole results? | Sentences | Whole results: safer against a leak, but loses much of the sports news |
| B | The three new sports rules? | Yes, for search text only | Only today's rule: it misses most ways sports odds are written |
| C | The fill check: a pass condition of P3? | No, reported only | A condition: it needs a limit now, with no data to set it |
| D | Spread the research? | No (§5) | "New markets first", built and rehearsed with the rest |
| E | Rehearse again for 7 days after this? | Yes (§9) | Go straight to the epoch: its first days would be the first run of the new filter |

## 9. Order of work

1. This is approved. The count of §7 is read.
2. Built and reviewed while the second rehearsal goes on. **The server stays on 0.13.2.**
3. Around 2027-01-03 the second rehearsal has its 7 days and is reviewed: counts only.
4. The server gets the new release. The new `search_hash` starts a new rehearsal epoch by
   itself. The paper account and its open positions go on.
5. **7 more days.** The P3 plan wants the rehearsal to run what the epoch will run, and
   the filter changes forecasts, so the events entered a day are counted anew.
6. P3 plan v2 is brought up to date (§10 and point 10 of §11) and approved as a whole.
   No position is open. The epoch starts.

If the update is on 2027-01-03, step 5 ends around 2027-01-10. That is still the
mid-January start the plan counts with.

## 10. Tests

Written first.

1. Each example of §3 that must be cut is cut, and each that must stay stays. Plain
   numbers are kept: dates, scores ("won 3-1"), "2/3 of the votes", "+250 jobs", seasons
   ("2026/27").
2. The cut comes before the 1,200 characters. What is stored equals what was sent.
3. A result with nothing left is dropped. When all are dropped, research goes on as it
   does today without results, and the grade is capped at C.
4. The check of the model's answer gives the same result as before on every existing test,
   and the replay files do not change.
5. A changed pattern changes `search_hash`.
6. A fill check: the book unchanged, thinner, gone, and a failed read. In each case the
   order, the position and the status of the cycle are the same as without the check.
7. The forecast event holds the market's text, and the prompt built from it equals the
   prompt that was sent.

## 11. Release

One pull request, proposed as 0.15.0, because forecasts change. The number and the pull
request are asked for separately.
