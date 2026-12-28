# Changes before the evidence epoch (P3)

Status: **approved on 2026-12-28** (fourth draft, decisions in §8 as proposed). §3, §4 and
§6 are built. D2 (§5) waits for the count of 2027-01-02. The drafts changed after the
user's review and after two counts on the real text (§7).

Four changes were proposed: honest paper fills, research spread over the day, no crowd
prices in the search text, and a record of what the model read. Reading the code changed
two of them.

| | Proposal | Result |
|---|---|---|
| 1 | Cut crowd prices out of the search text | **Build**, before the epoch (§3) |
| 2 | Measure how optimistic a paper fill is | **Build**, decides nothing (§4) |
| 3a | Spread the research budget over the day | **No.** It would make P3 worse (§5) |
| 3b | Research new markets first (from the review) | **Decided by a count** on 2027-01-02, by a rule fixed now (§5) |
| 4 | Store the text the model read | **Mostly there already.** Add the market's own text (§6) |

## 1. Why before the epoch

The evidence epoch lasts at least 90 days and is void if the model, a prompt, the search
or a guarded setting changes. What changes a forecast has to be finished first.

| Change | Ends an epoch? | Must come first? |
|---|---|---|
| 1 Search text | Yes: `search_hash` changes | **Yes** |
| 2 Fill check | No: no decision, setting or prompt changes | No, but every fill before it goes unmeasured |
| 3b New markets first | No, but it changes which markets are looked at | Yes, if at all |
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

**Today's rule cannot simply be used on the text.** It was written for titles, and some of
its phrases count without any price. All of these would be cut (tried on 2026-12-28):

- "GDP growth of 2.1% beat the market consensus of 1.8%."
- "The euro fell despite market pricing of a hike."
- "The bookmaker Betway sponsors the club."

Asking for one of today's price cues besides the phrase does not help the first two: any
percentage is a cue, and so is the word "pricing". As a **title**, "US CPI tops market
consensus" costs the whole result today.

**Change.** Search results get a rule of their own, for title and text:

| Cut when the sentence has | Cut | Kept |
|---|---|---|
| a venue's name and a price cue (as today), or "pays", "ask", "bid" | "Kalshi has it at 18%." | "The Polymarket CEO spoke." |
| words that are always about a price: betting odds, moneyline, implied probability, market odds | "Betting odds favour Arsenal." | |
| bookmaker, sportsbook, market consensus, market pricing: **only with odds, ¢, a percentage given as a chance, "market pricing … chance", or "market consensus now / over time"** | "Market pricing implies an 80% chance of a cut." | the three sentences above |
| "Yes" or "No" at a percentage, when the result names a venue or states another price | "Yes is at 80.5%." | the same beside "poll" or "survey", or on a page without any price |
| American odds, when the result has two of them or a betting word | "Lakers -150 vs. Celtics +130" | "Payrolls rose +250 jobs." |
| fractional or decimal odds, or a number of points, right next to a betting word | "5/1 to win", "favourites at 2.40", "3-point favorites" | "2/3 of the votes to win" |
| "favored by" a number of points | "The Lakers are favored by 6.5 points." | the same beside "poll" or "survey" |
| "odds" and at least two decimal or fractional prices | "Odds: Arsenal 2.40, Draw 3.30." | "Against the odds, the share rose from 2.40 to 3.10." |
| a point spread or total, when the result has a betting word | "Lakers (-6.5) … over/under 221.5", "over/under is 221.5", "point total of 227.5" | "GDP fell (-1.5)" |
| nothing but odds, a spread or ¢ (a cell of an odds table), when the result has two American odds or a betting word | the lines "-150" and "+130" | "Lakers"; a bare percentage |

- **Title:** a result whose title matches is dropped whole, as today, but by this rule. So
  "Lakers -150 favorites over Celtics" goes, and "US CPI tops market consensus" stays.
- **Text:** only the sentence is cut, before the 1,200 characters are taken. One line
  about odds is common in a sports report. The line-up and the injuries around it are what
  the forecast needs. A result with no text left is dropped.
- **Pages about prices are dropped whole:** 5 or more sentences cut, or at least 3 that are a
  quarter or more of the text. What is left of an odds page or a price tracker says little
  about the event, and prices in forms no rule knows are still in it ("-1 pts 82%85%",
  "Amazon0.5%"). A news report with one or two such sentences keeps the rest. Counted is
  only the part the model would have read, as in §7.
- **Two American odds are looked for in the whole result**, because the text is split into
  sentences at every line break and after "vs.". A table or a pair would otherwise fall
  into parts that look harmless.
- **The check of the model's answer keeps its own rule,** because that one changes sizes.
  So the two are separate functions.
- `search_hash` covers the new function and all its patterns. It must also cover
  `_SENTENCE` and `_URL`, which it leaves out today.
- The number of sentences cut, of results dropped by this rule and, apart from them, of
  results dropped by their address is stored with the report and in the
  forecast event, so an over-eager rule shows. With `research.mode roles` it covers the
  researcher's search only.

Sports is why the odds rows matter: it was 56% of the eligible markets in the first 26
scans of the second rehearsal.

The rule is `src/pmbot/research/crowd_text.py`. It gives the wanted answer on all
examples of its tests. Most were written by hand, so they prove little: §7 tries it on the
real text.

**What stays.** Expert forecasts and polls ("a poll gives 62%") are evidence, not a crowd
price. Known gaps, not cut: "Traders see a 62% chance of a cut" and CME FedWatch (a market
price without a venue's name), a price in words ("heavy favourites"), 
bare percentages in a table, and decimal odds one to a line ("Arsenal 2.40") or without
the word "odds". Nor are "favored by 6.5" without "points", "6.5-point home favorites" and
"odds of 2.5". A venue in one sentence and its price in the next is not cut either. The filter lowers the leak; it does not end it. It
does not touch Claude's own web search, whose page text pmbot cannot read. The epoch uses
Tavily.

**Risk.** A sentence with a real fact and a price is lost, and a wrong match costs
evidence. News of the betting companies themselves is cut when it has a figure
("DraftKings shares fell 5%"), which matters only to markets about them. A betting word
makes figures in the whole text suspect, so "Investors are betting on a cut. GDP fell
(-1.5)" loses the second sentence, and so does a text with "favorite" in another sense.
"Favored" is too common in news and counts only for its own sentence; "against the odds"
and "at odds" do not count. Two signed numbers of three digits or more read as American
odds ("exports changed -1200, imports +300"). A lead in a poll is cut when the sentence
does not say "poll" or "survey" ("favored by 3 points, a Marist study says").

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

## 5. Which markets the research budget goes to

Each scan goes through the markets by volume. One whose report has expired (after 6 hours,
or 1 hour when it closes within a day) is researched again **in its old place**.

**Spread over the day: no.** While the whole budget goes in one or two cycles, that order
does little harm within the day. Released bit by bit, the budget would go to the same top
markets again and again (`p3_research_spread.py`, made-up list):

| A day's 16 runs | Different markets, report lives 6 h | 1 h |
|---|---|---|
| As they come (today) | 16 | 16 |
| Spread over the day | **4** | **1** |

**From day to day the same happens already** (found in the review). The next day all
reports have expired, and the top markets are researched again. The same script over many
days, with 31 events and 56 markets on the list as in the rehearsal's scans, each open 1 to
7 days:

| Volume order drawn again each day | Today: new markets / new events a day | New markets first |
|---|---|---|
| 0% | 4.7 / 2.6 | 14.1 / 7.5 |
| 30% | 6.9 / 3.8 | 14.4 / 7.6 |
| 100% | 9.6 / 5.4 | 14.0 / 7.6 |

- P3 needs 2.5 new events **entered** a day, and only some of those researched are entered.
  So this can be the real limit. The list is made up; only the count can tell.
- About 7.6 new events a day is then all the list offers. More budget would not help.
- A second look is not all waste: a market refused yesterday can be entered today.
- The scan also researches markets **pmbot already holds** once their report expired. That
  uses a place of the 16 and cannot lead to an entry. Held positions have their own budget.

**The change, if it is built:** markets with no report yet come first, by volume. Then
those researched before, by volume. Held markets come last. No change to the budget, the
gates or the sizing.

**The rule.** On 2027-01-02, over the full UTC days from 2026-12-29 to 2027-01-01, it is
built only if **both** hold:

1. more than a third of the scan's runs went to an event researched on an **earlier day**;
2. fewer than 2.5 new events a day were entered.

It cannot wait for the review of 2027-01-03, because the 7 days after it must run the final
version.

The second draft had only the first condition, and did not say "on an earlier day". Both
were changed after the counts of 2026-12-27 and 28 were seen: 4 new events entered on each
day, on the first of them in less than 10 hours. These two days are not in the window. On
the second, 5 of 16 runs went to an event of the day before (31%). The
reason for the second condition: a change of which markets are looked at needs a problem to
solve, and the P3 plan already names it, fewer than 2.5 a day. Counts only, no result, were
used.

If it is built, §1.1 of the P3 plan changes too: it says that markets are researched in
the order of volume. The result is then about a wider set of markets, with less volume.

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

`pre_p3_counts.py` opens the rehearsal's database read-only and changes nothing on the
server. It prints no price paid, no return and no P&L:

- for the rule of §3: sentences cut, results with nothing left, results dropped, titles,
  reports left without any result, and the sites with cuts;
- for each UTC day: runs, how many went to a new market, to a new event, to an event of an
  earlier day, and to one already entered, and how many new events were entered;
- with `--show 30`: up to 30 of the cut sentences, of what is left in results that lost
  one, and of the titles of dropped results.

The first two counts also compared a draft of the rule with today's title rule.

A count cannot say whether a cut was **right**. The user reads the 30: if more than 3 of
them are not about a price, the rule is changed and tried again. Also when more than 20% of
the results have nothing left. The missed prices cannot be counted this way.

**Two counts on 2026-12-28,** on 266 results of 33 reports. The second one, with two missed
phrases added:

| | |
|---|---|
| Reports that read at least one crowd price | **25 of 33 (76%)** |
| Results with one | 61 of 266 (23%) |
| Sentences cut | 165 of 3,787 (4%) |
| Results with 3 or more cuts, with 5 or more | 20, 11 |

- The leak is large, so §3 is needed before the epoch. The cost in text is small.
- Of 30 cut sentences shown, one was wrong: "30%)", part of a market's own rules. The limit
  was 3. All six bare percentages were then looked at with the line before: at least that
  one was no price. So percentages are no table cells any more.
- What was left in results with 3 or more cuts was mostly pieces of odds pages, some with a
  price in another form. Hence the rule for whole pages. By these counts it drops between
  11 and 20 results of 266 (4% to 8%). It was set after the text was seen and has not been
  counted itself.
- Today's title rule cuts little here that the draft keeps (8 sentences), and none of the 8
  states a price. The wrong cuts of economic news that the review showed did not come up:
  this list had few such markets.

**The built rule, counted on 2026-12-28** on the same 266 results: 177 sentences cut (5%),
11 results dropped whole (4%), no report left without a result. All 11 dropped are pages
of odds or market prices by their titles. Of 30 cut sentences shown, none was plain news;
one long line held recent results of a team together with its spreads. In what was left
stood one more price, twice: "Yes is at 80.5%". The row for it was added after this count,
and after a review the sports forms it had missed ("favored by 6.5 points", "Oddsmakers
have the Lakers at -150", "Odds: Arsenal 2.40, Draw 3.30", "over/under is 221.5", "point
total of 227.5"). Counted again with these: 186 sentences cut (5%), 13 results
dropped whole (5%), again all pages of odds or prices, and no report without a result. Of
30 cut sentences shown, again none was plain news.

That count also showed the row for "Yes is at 80.5%" did not work: the page names no venue.
It now counts too on a page that states another price, as this one does. Counted a third time, all six such lines are cut.

A second review then found that "favored" anywhere in a text cost it plain economic
figures. The word now counts only within its sentence. The server's results hold few such
texts, so the counts could not show it.

## 8. Decisions

| | Question | Proposal | Alternative |
|---|---|---|---|
| A | Cut sentences or drop whole results? | Sentences in the text. A price in the title drops the result, as today | Whole results always: safer against a leak, but loses much of the sports news |
| B | A rule of its own for search results (§3)? | Yes, for title and text, tables included | Today's rule: it cuts economic news and misses most sports odds |
| C | The fill check: a pass condition of P3? | No, reported only | A condition: it needs a limit now, with no data to set it |
| D1 | Spread the research over the day? | No | — |
| D2 | New markets first? | By the two conditions in §5, on 2027-01-02 | Build it now, without the count |
| E | Rehearse again for 7 days after this? | Yes (§9) | Go straight to the epoch: its first days would be the first run of the new filter |

## 9. Order of work

1. This is approved. The counts of §7 are read (done), and the rule of §3 is settled.
2. §3, §4 and §6 are built (done) and reviewed. **The server stays on 0.13.2.**
3. 2027-01-02: the count for D2.
4. Around 2027-01-03 the second rehearsal has its 7 days and is reviewed: counts only.
   Then the server gets the new release. The new `search_hash` starts a new rehearsal
   epoch by itself. The paper account and its open positions go on.
5. **7 more days,** to about 2027-01-10. The P3 plan wants the rehearsal to run what the
   epoch will run, and the filter changes forecasts, so the events entered a day are
   counted anew.
6. P3 plan v2 is brought up to date (§1.1 if D2 is built, §10, point 10 of §11) and
   approved as a whole.
7. `pmbot kill` stops new entries. The epoch starts only when **no position is open**.
   Markets close within 7 days, so waiting takes until about **2027-01-17**. It can take
   longer when a result is disputed. Selling what is left on paper is allowed and quicker,
   and costs nothing that counts (P3 plan §3).

From 2027-01-17 to 2027-10-07, the date until which Haiku 5.5 is promised, are 263 days:
600 events are 2.3 a day, as in the P3 plan.

## 10. Tests

Written first.

1. Each example of §3 that must be cut is cut, and each that must stay stays, in a title
   and in the text, tables included. Plain numbers are kept: dates, scores ("won 3-1"),
   "2/3 of the votes", "+250 jobs", seasons ("2026/27"). So are the sentences that §7
   showed to be cut wrongly.
2. The cut comes before the 1,200 characters. What is stored equals what was sent.
3. A result with nothing left, and a page about prices, is dropped. When all are dropped, research goes on as it
   does today without results, and the grade is capped at C.
4. The check of the model's answer gives the same result as before on every existing test,
   and the replay files do not change.
5. A changed pattern changes `search_hash`, `_SENTENCE` and `_URL` included.
6. A fill check: the book unchanged, thinner, gone, and a failed read. In each case the
   order, the position and the status of the cycle are the same as without the check.
7. The forecast event holds the market's text, and the prompt built from it equals the
   prompt that was sent.

8. If D2 is built: new markets first, then the others, held ones last, each by volume; the
   budget and what a cached report is used for stay the same.

## 11. Release

One pull request, proposed as 0.15.0, because forecasts change. The number and the pull
request are asked for separately.
