# Forecasting Method

pmbot's research follows this method, and so should you when the user brings their own estimate. Adapted from the `prediction-markets` skill in ai-trader-skills (see "Not taken over" below for what was left out).

## Three Ways to Estimate

Estimate each one separately, then combine them. A single number from a single method is the most common forecasting error.

| Method | What it is | Trap |
|---|---|---|
| **Base rate** (outside view) | Pick the narrowest reference class that still has enough history, and use its frequency. This is the prior. | A reference class picked to fit the answer you want |
| **Decomposition** | List the conditions YES needs, then multiply each one's probability *given the ones before it*. Use it as a cross-check. | Treating linked steps as independent; too few steps, so the product comes out too high |
| **Evidence** (inside view) | Start from the prior and update on specific, recent, reliable evidence. | Counting the same fact again in another method; a vivid story standing in for evidence |

Combine them in odds, not by adding percentage points. Move off the prior only by an amount you can justify. If you cannot justify a likelihood ratio, the honest update is small. Shifting a 20% prior "up by 10 points" for each news item is not a method.

Example of an update in odds: prior 20%, which is odds of 1:4. Evidence that is twice as likely if YES is true (likelihood ratio 2) gives odds of 2:4, which is 33%. It does not give 40%.

## Plausible Range

`probability_low` to `probability_high` is a judgement of uncertainty, not a calibrated confidence interval. It is wide when evidence is thin or the methods disagree. pmbot uses it in two ways:
- quarter-Kelly when the range is wider than `research.max_range_width`, or when there is no range;
- a warning when the edge disappears at the unfavourable end of the range.

Neither use makes the range a guarantee. Until coverage has been measured on resolved markets, do not treat the low end as the "real" probability.

## Bias Checklist

Before trusting an estimate (pmbot's or the user's), check for:
- **Recency:** would dropping the newest data point move the estimate a lot?
- **Narrative:** is a compelling story doing the work that evidence should do?
- **Conjunction:** does "X and then Y and then Z" really have a high probability?
- **Availability:** is the evidence important, or just easy to recall?
- **Anchoring:** has the estimate absorbed the market price or bookmaker odds? Check `market_odds_mentions`; a hit there is *possible* anchoring.

## Reading the Evidence Record

`analyze --json` reports carry `evidence_mode` (`web` or `none`), `web_results`, `unverified_sources` and `evidence_grade_reported`. With `evidence_mode: none` the estimate rests on the model's own knowledge, which may be out of date for news-driven questions: say so. An `evidence_grade` lower than `evidence_grade_reported` was capped by pmbot (no web results, or no cited source among them). List `unverified_sources` as unverified, never as evidence.

## Reading a Roles Report

With `research.mode=roles`, `analyze --json` reports carry `research_mode: "roles"` and `roles`: the resolution analyst's `flags` and the adversarial reviewer's `items`, each with the policy `effect` (in this version always `display_only`). The probability is the researcher's alone. Quote the flags and counter-evidence next to the estimate as risks, never as a reason to change the number or the size yourself; only the policy table may change sizing. An item's `source_origin` says where its URL came from: `reviewer_search` (the reviewer found it), `forecaster_source` (a source the forecaster cited and its search returned; not new evidence), or `not_found` (in no search: treat it as unverified). `roles.complete: false` means a role failed: AI orders refuse the report, refresh it.

## Reading the Mode Comparison

`pmbot backtest --mode ab --json` compares `research.mode` roles with single on paired forecasts (`research.ab_fraction` samples them). Report the paired Brier difference (roles − single; negative favours roles) with its interval, the scored pair count and the warnings. Under 30 scored pairs, or with an interval that includes 0, say there is no evidence either way. While the policy is all `display_only`, the difference is the noise floor of the researcher, not an effect of the roles. Never recommend changing `research.mode` from this report alone: the rule is in roadmap v0.9 §9. Only recorded reads count (`reads` in the JSON; `--record` keeps one per `research.ab_read_every_days`). Quote how many crossed the line and whether the direction held across them; one crossing read is not evidence.

## Reading Forecast Memory

`pmbot memory <market> --json` (or `--category X`) shows how pmbot's own resolved forecasts in that category scored, as of now:
- `stats.n` below 30 is an anecdote: say so, and draw no conclusion from it.
- `stats.bias` > 0 means past forecasts were too high on YES on average; `stats.skill` < 0 means they did worse than the market price at the time. Mention it next to the new estimate as context, never as a correction you apply to the number.
- The memory changes nothing in pmbot (no prompt, size or gate reads it). Do not adjust a Kelly size or a probability yourself because of it.
- With `--as-of`, the figures are what pmbot could have known at that time; use it when explaining a past decision.

## When the User Brings a Number

"I think it's 80%." Do not size on it straight away:
1. Ask what they know that the market does not. "It feels likely" is not an edge.
2. Ask for their base rate, and whether the 80% survives a decomposition into the steps YES needs.
3. Name any bias from the checklist that fits their reasoning.
4. Run `pmbot analyze <ref> --paper --json` and compare the range and the three method estimates with their number.
5. If they still want to trade on their own number, size it at quarter-Kelly at most, state that the size rests on their estimate rather than pmbot's, and follow the safety checklist.

## Not Taken Over from the Source Skill

- **"Polymarket charges 0% fees":** not assumed. pmbot books an estimated fee for each fill from the market's fee schedule, `analyze`/`scan` show the edge net of the estimated taker fee, and the Kelly size is net of it (no size when the fee schedule is unknown). The scan signal and the liquidation figures in `review` are still gross.
- **"Buy near-certain favourites" (the favourite–longshot bias):** this conflicts with pmbot's sanity gate (3–97%). Revisit only if `pmbot calibration` shows skill at the extremes.
- **A Fermi example that raised its own result from 14% to "about 30%" without a reason:** this is exactly the unjustified adjustment the method warns against.
- **Adding percentage points to a base rate:** replaced by updating in odds.
- **Stop-losses, R:R ratios, leverage:** a binary contract's maximum loss is its cost. The useful exit signal is `pmbot review`, which compares the model value with what the bids pay.
