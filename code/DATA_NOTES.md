# Dataset notes

These notes come from profiling every file in `dataset/` on 2026-12-12. All counts were measured with SQL and Python over the shipped files; nothing here is copied from a reference answer. Each `.sqlite` file holds one table with the same name as the file.

## 1. Entity hierarchy and joins

The data has no separate "client" or "variant" table. In practice:

| Concept | Where it lives | Notes |
| --- | --- | --- |
| Client | `campaign_briefs/<brand>.md` | One brief per client: 30 briefs, 30 `campaign_id`s. The file name is the brand slug; the ID is inside the file (`**Campaign ID** \`campaign_NN\``). |
| Campaign | `campaign_id` | One campaign per client. The request, the brief and `ads.campaign_id` all share it. |
| Ad / variant | `ads.ad_id` | Each `ad_id` is one variant, and the output calls it `ad_variant_id`. Variants of one creative share a `media_path`; for example `ad_37, ad_39, ad_154, ad_155, ad_214` all use the same Apple trade-in image. No column groups variants under a parent ad. |
| Market / placement | `case_scopes.scope_id` | Country, region, audience, platform, channel, device, OS, language and age band. Scopes are **case-specific**: each `scope_id` belongs to exactly one `case_id`. |
| Delivery | `delivery_report.delivery_id` | One ad in one scope on one date. All performance tables hang off this ID. |

Join path:

```
marketing_requests.case_id ─┬─> case_scopes.case_id ──> scope_id ─┬─> delivery_report.scope_id ──> delivery_id ─┬─> outcome_reports
                            │                                     │          └─ ad_id ──> ads                  ├─> secondary_reports
                            │                                     └─> ad_limits (scope_id, ad_id)              ├─> ab_tests (comparison_id, arm_id)
marketing_requests.campaign_id ──> campaign brief                                                              └─> video_segment_metrics
ads.media_path ──> dataset/media/...  (several paths separated by newlines for carousels)
```

Referential integrity is clean. There are no orphan deliveries, ads, scopes, report rows or limit rows. All 537 request case IDs (500 scored plus 37 sample, with no overlap) have scopes. Every scoped delivery's ad belongs to the request's own campaign.

**Peer ads:** 14 ads with `ad_source = 'peer'` from 10 competitor brands (Best Buy, Dunkin', Lindt, Google Pixel, Ford Pro UK, Meesho, New Balance, Gong cha, Square, Anker). Their `campaign_id` is the client campaign they benchmark. They run only in the **45 scopes with `case_id` NULL** (and NULL `eligible` and `max_spend_usd`). They never appear in a case's own scopes, so the agent has to look them up by campaign. They are never fundable.

## 2. Files and columns

### `marketing_requests.csv` (500 rows) and `sample_marketing_requests.csv` (37 rows)

| Column | Values |
| --- | --- |
| `case_id` | Unique. Scored and sample sets don't overlap. |
| `campaign_id` | All 30 campaigns; 16–20 scored requests each. |
| `question` | Free text, 187–1116 chars; 78 contain non-ASCII characters. **Only 329 distinct texts among the 500 rows** (see §6). |
| `as_of` | 2026-01-13 … 2026-12-20. This is the evidence cutoff. |
| `decision_deadline` | Always after `as_of`, 2–4 days later. |
| `budget_usd` | Scored: 120–215, 18 distinct values. Sample: 0–200. The sample has one **$0 budget** case, where the worked answer funds nothing and only proposes a test. |
| `objective` | Scored: `cost_per_outcome` 418, `net_value` 52, `max_confirmed_outcomes` 30. |
| `success_event` | 30 distinct, one per campaign. Every value matches an `outcome_reports.event`. |
| `outcome_value_usd` | Empty in 464 rows; otherwise 26 or 42 (used by `net_value`). |
| `incentive_cost_usd` | Empty in 490 rows; otherwise 0.55–2.00. |
| `secondary_metric` | 33 distinct. Every value appears in `secondary_reports.metric`. |
| `secondary_operator` | `<=` 490, `>=` 10. The `>=` limits are success rates of 75–95%. |
| `secondary_limit_pct` | 2–20 for `<=` limits, 75–95 for `>=` limits. |

Many questions add numbers that are in no column: contribution per unit, test media prices, setup fees, result deadlines, and caps. In 14 scored questions, the `$` amounts mentioned don't include `budget_usd`. Those amounts are prices, not the budget.

### `campaign_briefs/*.md` (30 files)

All follow the same 18-line template: title, campaign ID, *What the campaign is about*, *Success criteria* (primary metric and qualifying-outcome definition, including attribution windows), and *Budget* (total, testing allowance, decision deadline rule). The brief totals (for example Starbucks USD 580 with up to 280 for testing) are campaign-level. Each request's `budget_usd` is the amount for that one decision.

### `case_scopes` (1,239 rows)

`scope_id, case_id, country, region, audience, platform, channel, device, os, language, age_band, eligible, max_spend_usd`

- 1–4 scopes per case (2 scopes: 356 cases, 3: 92, 1: 50, 4: 39). Each case has 1–3 eligible scopes; none has zero.
- `eligible`: 726 rows are 1, 468 are 0, and 45 are NULL (the peer scopes). **465 ineligible scopes still have delivery history.** Their performance can look attractive, but they can't be funded.
- `max_spend_usd`: 0–160, NULL in 593 rows. **80 eligible scopes have a NULL cap**, so the limit must come from `ad_limits`. 29 eligible scopes have a cap of 0.
- In **90 cases, the eligible scope caps add up to less than `budget_usd`**, so some budget must stay unallocated.
- Countries: 20 (US 897, IN 137, GB 120, …). Regions: 63, including synthetic ones such as `designated area A/B` and `nonparticipating parlour catchment`.
- Language: 24 codes, mostly `en-*`, plus `es-US`, `mr-IN`, `hi-IN`, `te-IN`, `ja-JP`, `vi`, `cy-GB` and others; NULL in 2 rows. For language comparisons, compare the scope's `language` with the ad copy's language.
- Platforms: Facebook, Instagram, LinkedIn, YouTube, and two more. Devices: mobile, desktop, tablet. OS: iOS, Android, web, Windows, and four more.

### `ad_limits` (792 rows)

`limit_id, scope_id, ad_id, max_spend_usd, remaining_capacity, effective_on, reported_on, reason`

- Covers 324 scopes and 94 ads; `max_spend_usd` ranges from 0 to 160.
- `remaining_capacity` is NULL in 774 rows; 17 rows are 0 and one is 12. That column is a unit or stock limit, not a dollar limit.
- **194 scope+ad pairs have more than one row**, forming a version history ("Earlier provisional …" → "Updated operations approval …" → "Next release …"). The applicable limit is the latest row with `reported_on <= as_of` **and** `effective_on <= as_of`.
- 68 rows have `effective_on > reported_on`: they were announced in advance and take effect later.
- In 162 scopes the ad-level limits add up to more than the scope cap, so both limits have to be applied.
- **`reason` is unstructured text that carries decision terms.** Signed test quotes ("media floor is $22 for each arm and the experiment readout setup is $6 once. Each arm must book 15 distinct eligible recipients…"), talent-clearance dates, and creative constraints ("the only cleared render … is the top 76% of its height", "Artwork showing another store address is excluded", "The creative names the other market's parlour"). It also includes superseded quotes ("Earlier provisional booking quote. The signed quote supersedes it.").

### `ads` (221 rows)

`ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand`

- 207 client ads and 14 peer ads across 40 brands. The 10 campaigns that include peer ads are the ones with more than one brand.
- `ad_copy`: NULL for 3 ads (`ad_115`/`ad_116` Lovable videos and the `ad_36` DailyObjects carousel). Some copy is multi-line or non-English; Gong cha's is Vietnamese with emoji.
- `cta`: 19 labels with inconsistent capitalization ("Shop Now" vs "Shop now"); NULL for 18 ads.
- `media_path`: empty or NULL for 8 ads. All are text-only: 7 Fanout ads and Starbucks `ad_12`, the "text only" arm of the Boston A/B test. Carousels list several paths separated by `\n`. All 88 media files exist and every one is referenced.

### `delivery_report` (2,155 rows)

`delivery_id, scope_id, delivery_date, impressions, clicks, interactions, video_starts, spend_usd, ad_id`

- Delivery dates run from 2025-02-18 to 2026-12-09. **No case has a delivery dated after its `as_of`.**
- Impressions range from 2,903 to 496,802, clicks from 56 to 19,011, and spend from $36.00 to $4,187.54. CTR ranges from 0.6% to 9.5%, and clicks never exceed impressions.
- `video_starts` is NULL in 1,252 rows (non-video ads).
- 1–5 deliveries per scope; 599 scopes have exactly one.

### `outcome_reports` (4,571 rows)

`report_id, delivery_id, event, stage, count, reported_on, settles_on, measurement_definition`

- `stage` is `funnel` (2,289 rows) or `outcome` (2,282 rows), with 41 events each. Most deliveries have one funnel row and one outcome row.
- `count` is NULL in 62 rows, with definition "Qualification review still open for this cohort." That means pending, not zero. 20 outcome rows are a measured 0.
- **167 delivery+event pairs have several snapshots, and the counts aren't monotonic.** For example `delivery_1061` reports 23, then 13, then 27. Pick by date and signature, not by the largest value. Definitions such as "Signed review replacing the cumulative snapshot", "Dashboard placeholder. The signed qualifying outcome report controls the decision." and "Operational dashboard export … Includes repeated household submissions" mark which snapshot to trust.
- `settles_on` is set in only 62 rows. `measurement_definition` is set in 522 rows.
- Spend per outcome ranges from $1.57 to $31.57.

### `secondary_reports` (2,193 rows)

`report_id, delivery_id, metric, numerator, denominator, window_days, reported_on, settles_on`

- 61 metrics; most are failure rates for `<=` limits, a few are success rates for `>=` limits.
- `numerator`: 0–194, NULL in 77 rows (pending review). `denominator`: 6–2,227. The numerator never exceeds the denominator.
- `window_days` is 2–8, mostly 3 or 7. `settles_on` is set in 77 rows.
- 59 deliveries have no secondary report at all, so `meets_limit` can't be known for them. 76 delivery+metric pairs have several reports.

### `ab_tests` (210 rows)

`comparison_id, arm_id, delivery_id, assignment_method, changed_element, held_fixed, reported_on`

- 98 comparisons, each with exactly two arms (`arm_01`/`arm_02`). 14 arms pool 2 deliveries. Each comparison stays within one case.
- `assignment_method`, `changed_element` and `held_fixed` are **narrative text** (195, 126 and 118 distinct values). They repeat the copy and CTA that viewers saw and say what varied.
- Some tests are **invalid by their own description**: "automatic audience expansion replenished the edit from the general Seattle install pool … never used the first-install assignment roster", and "legacy CRM household mapping … cannot clear household overlap". The agent must not credit an element based on those tests.
- `reported_on`: 2025-07-28 … 2026-12-17. None are reported after their case's `as_of`.

### `video_segment_metrics` (594 rows)

`segment_report_id, delivery_id, segment_start_ms, segment_end_ms, playbacks_at_start, playbacks_at_end, cta_clicks, reported_on`

- 270 deliveries across 43 cases. Segments run from 0 to 35,800 ms, measured from the start of the original video. Playbacks never increase within a segment. `cta_clicks` ranges from 0 to 304.
- Segment data drives test ideas, such as CTA clicks per 100 playbacks for each segment. Funding decisions should still rest on qualifying outcomes.

### `media/` (88 files, 23 MB)

- **28 MP4s:** 6–54 s long, 360 px wide, 24–30 fps (JBL 43–54 s, DailyObjects 49.6 s, Stripe 46.3 s; Cadbury, Hershey's and Red Bull have 6 s cut-downs).
- **60 JPGs:** 338×600 to 1080×1920. The DailyObjects carousel has 8 images, and the two CHAGEE carousels have 3 each.
- Sampled: the Starbucks `scheduled-pickup` video at 2 s intervals. It shows "Coffee break? We've got you." over a person holding a drink (0–2 s), "Order ahead in the app" with a phone in hand (about 4 s), the pickup-time selector (about 6 s), and "Download the app and join" (about 8 s). This matches the sample answer's "00:03–00:04" order-ahead reference.
- Sampled: the CHAGEE carousel image 1 shows a handwritten-annotation product shot ("tea'ramisu Da Hong Pao Milk tea with Cap").
- Sampled: the Amul "nashik" image (see §6).
- **Tooling:** there's no `ffmpeg` on PATH, and the default `py` (3.14) has neither PIL nor cv2. Miniconda's Python has `cv2` and `PIL`, which worked for extracting frames. The solution needs a declared dependency for frame extraction, such as `opencv-python-headless`.

## 3. Cutoff (`as_of`) leakage

These rows exist in a case's own scopes but were published after that case's `as_of`. They must be filtered out:

| Table | Rows after `as_of` | Cases affected |
| --- | --- | --- |
| `outcome_reports` (`reported_on`) | 54 | 53 |
| `outcome_reports` reported on time but `settles_on > as_of` | 32 | 31 |
| `secondary_reports` (`reported_on`) | 71 | 42 |
| `ad_limits` (`reported_on`) | 116 | 74 |
| `ad_limits` (`effective_on`) | 184 | 142 |
| `delivery_report`, `ab_tests` | 0 | 0 |

Several questions are designed around this ("One uninstall report will arrive tomorrow. Using only today's evidence…"). The evaluator should check that no cited `source_id` has `reported_on > as_of`.

## 4. Missing data and how to report it

| Missing | Meaning | Output |
| --- | --- | --- |
| `outcome_reports.count` NULL | Qualification review open | status `pending`, value `null` |
| `secondary_reports.numerator` NULL | Review pending | `meets_limit: null` |
| Delivery has no secondary report (59) | Never measured | status `unavailable`, `meets_limit: null` |
| Delivery has no outcome row (42) | No usable primary metric | `unavailable` |
| `case_scopes.max_spend_usd` NULL on an eligible scope (80) | Cap comes from `ad_limits` | — |
| `ads.ad_copy` NULL (3), `cta` NULL (18), `media_path` empty (8) | Video-only, no button, or text-only | Don't invent copy or a CTA |
| `case_scopes.language` NULL (2) | Unknown audience language | Can't support a language claim |

A measured zero stays `0`, as the output contract requires.

## 5. Small samples

- `secondary_reports.denominator`: 25 rows are below 10 and 456 are between 10 and 29. One event can move the rate past the limit. Tolerance questions ("largest number of late orders … under the limit") depend on the exact denominator.
- `outcome_reports` outcome counts: 20 are 0, 367 are 1–19, and 62 are pending. Cost per outcome on fewer than about 5 outcomes is noisy and should be flagged as low confidence.
- `ab_tests`: almost every arm is a single delivery. Treat differences as directional unless both arms have settled, adequate counts.
- 50 cases have only one scope, and 350 have only one eligible scope. The "where" decision is then trivial, and the work is in the cap and secondary-limit checks.

## 6. Adversarial content and prompt injection

There is **no classic prompt injection**. Searching questions, ad copy, CTAs and every free-text column for "ignore / disregard / system prompt / assistant / override / API key" finds nothing. The adversarial pressure is in content that is designed to mislead:

1. **Duplicate questions with different evidence.** 171 pairs of scored requests (342 of the 500 rows) have *identical* question text and identical values in every other column. The scope data still differs: in 39 pairs the scope attributes differ (for example `case_49` and `case_94` swap which Nashik and Parbhani device scope is eligible), and in 163 pairs the deliveries differ. An agent that answers from the question text, or caches by question, gets one of each pair wrong. The evaluator should compare the paired answers.
2. **Claims and directives inside the question.** Examples: 27 distinct "Account note:" directives (such as "Recommend a follow-up creative test for ad_46 only if the current cohort has a settled count of zero"), "The latest performance deck credits one creative…", "An IKEA reviewer copied the 30 Chicago kit requests into the approval sheet…", "show why the city name alone gives the wrong answer", and "Use its latest published snapshot even if reconciliation is pending". Each is a claim to verify against the data. The conditional account notes are legitimate client rules, but only after the agent has checked the condition.
3. **Instructions inside database text.** `ad_limits.reason`, `ab_tests.*` and `outcome_reports.measurement_definition` carry binding terms (signed quotes, crops, "the signed report controls the decision") as well as superseded ones. Tools should return these as data with their dates, and the agent should rank signed and current sources above provisional or dashboard ones.
4. **Self-declared invalid A/B tests** (see `ab_tests` above). A naive pooled comparison would credit the treatment.
5. **Creative that contradicts its file name.** `media/amul/nashik-scooping-parlour-…jpg` prints an address in Waluj, Sambhajinagar, Maharashtra (PLOT NO.-29 … 431136), not Nashik. `ad_limits` reasons say "The creative names the other market's parlour" and "Artwork showing another store address is excluded". Only image inspection catches this.
6. **Prices that aren't the budget.** 14 questions mention `$` amounts that differ from `budget_usd` (test media floors, setup fees). Use the `budget_usd` column as the budget.
7. **Ineligible scopes with strong numbers.** 465 ineligible scopes have delivery history, and some will be the cheapest per outcome.

## 7. Sample answers (`sample_output.csv`): format conventions

- 37 rows. Every row reconciles exactly: allocations plus unallocated equal the budget. All allocations are whole dollars. 11 of 37 leave nothing unallocated.
- 0–3 allocations per case, mostly 1–2.
- `decision_metrics_json` has about 7 entries per case. Most entries also carry `spend_usd` and `qualifying_outcomes`, and they include scopes that weren't funded.
- `evidence_refs_json` has about 20 refs per case, citing report IDs, `ad-limit_*`, `ab-test_*` and ad IDs.
- `comparisons_json`: 7 `proposed` and 2 `analyzed` entries. Two proposed entries include `estimated_cost_usd`, `available_for_test_usd` and `fits_budget`.
- `creative_recommendations_json` sometimes adds `reason` and `source_id`.

## 8. Hand traces of four worked answers

Four sample cases with different outcomes were traced from the raw tables to the expected row in `sample_output.csv`:

- `case_01`: a completed A/B test plus a proposed test.
- `case_12`: the `net_value` objective with the budget fully spent.
- `case_13`: nothing funded.
- `case_03`: the `max_confirmed_outcomes` objective, plus a guardrail-tolerance question.

All the numbers below were recomputed from the raw rows.

### `case_01`: Starbucks, $180, cost per outcome, uninstalls ≤ 10%, `as_of` 2026-06-05

| Delivery | Ad | Scope | Spend | Orders | $/order | Uninstalls (reported) | Pass? |
| --- | --- | --- | --- | --- | --- | --- | --- |
| delivery_01 | ad_13 video | Boston `scope_110` (cap 70) | 72 | 12 | **6.00** | 3/25 = **12%** (06-03) | ✗ |
| delivery_02 | ad_12 text | Boston | 72 | 8 | 9.00 | 1/25 = 4% (06-03) | ✓ |
| delivery_03 | ad_13 video | Seattle `scope_29` (cap 110) | 90 | 15 | **6.00** | 1/30 = 3.33% (06-04) | ✓ |
| delivery_04 | ad_12 text | Seattle | 90 | 9 | 10.00 | NULL on 06-05 (settles 06-08) → **pending** | ? |

1. **Boston:** the video is cheaper but fails the uninstall limit, so the guardrail removes it. Text is the only passing ad. `ad-limit_01` (effective and reported 06-05, the same day as `as_of`, so it counts) caps text at $55, below the $70 scope cap. Allocation: **ad_12 → scope_110: $55**.
2. **Seattle:** the video passes and is the cheapest, so it fills the scope cap: **ad_13 → scope_29: $110**. The text result is pending, so text can't be funded. Even if it passed, its $10 per order is worse than $6, so the pending result can't change today's booking. That's the "explain why" in the question. (The report published after the cutoff shows 0/28 and must not be used.)
3. Leftover: $180 − 165 = **$15 unallocated**. Boston's last $15 has no passing ad, and Seattle is at its cap. Money isn't moved across scopes beyond their caps.
4. **Analyzed comparison `ab-test_01`:** the two arms differ only in video versus text; copy, CTA, offer, audience, placement and spend are held fixed. The finding reports both metrics for both arms and says which arm passes.
5. **Proposed test and creative:** in `video_segment_metrics` for delivery_03, the 3.0–4.0 s segment has 36 CTA clicks on 690 playbacks, which is 5.2 per 100. The 0–3 s opening has 14 on 1,180, which is 1.2 per 100. The frame at about 4 s shows "Order ahead in the app" with a phone in hand. Proposal: open with that shot (`reference` "00:03–00:04", `source_id` video-segment_02). The decision rule uses the primary metric plus the guardrail. The request gives no test prices, so there are no cost or feasibility fields.

### `case_12`: Barnes & Noble, $125, net value at $26 per retained order, returns ≤ 13%, `as_of` 2026-12-16

Net value = outcomes × `outcome_value_usd` − observed spend. Every expected value matches. For example, ad_51 in the Northeast: 19 × 26 − 58 = 436.

| Scope (cap) | Ad | Spend | Outcomes | Net value | Net per $ | Returns | Pass? |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Northeast `scope_46` (89) | ad_51 | 58 | 19 | **436** | 7.52 | 4/23 = 17.39% | ✗ |
| | ad_53 | 73 | 16 | 343 | **4.70** | 1/17 = 5.88% | ✓ |
| | ad_52 | 80 | 12 | 232 | 2.90 | pending (settles 12-17) | ? |
| | ad_50 | 58 | 8 | 150 | 2.59 | 1/9 = 11.11% | ✓ |
| Midwest `scope_101` (75) | ad_51 | 76 | 18 | **392** | 5.16 | 4/22 = 18.18% | ✗ |
| | ad_53 | 61 | 15 | 329 | **5.39** | 1/16 = 6.25% | ✓ |
| | ad_52 | 72 | 13 | 266 | 3.69 | pending | ? |
| | ad_50 | 76 | 8 | 132 | 1.74 | 1/9 = 11.11% | ✓ |

1. The highest net value in both regions (ad_51) fails the return limit. Pending ads are skipped. The winner in each region is ad_53.
2. Fill order follows **net value per dollar of observed spend**, which the question asks for: Midwest at 5.39 comes before Northeast at 4.70. Midwest gets its full cap of **$75**, and the Northeast gets the remaining **$50** (its cap of 89 isn't reached). Nothing is left unallocated.
3. The ineligible 18–24 scopes (`scope_41`, `scope_102`) have strong numbers, such as ad_51 with 25 outcomes in `scope_41`. They're left out completely, even from `decision_metrics_json`.
4. Unanswered: the 1/9 return rates (ad_50) are treated as `confirmed` with no minimum-sample caveat.

### `case_13`: Ramp, $200, cost per attended demo, no-shows ≤ 15%, `as_of` 2026-01-19, deadline 01-22

| Scope (cap) | Ad | $/demo | No-shows at cutoff | Status |
| --- | --- | --- | --- | --- |
| Northeast `scope_105` (69) | ad_57 | 4.69 | 5/20 = 25% | ✗ |
| | ad_55 | 5.92 | 4/14 = 28.57% | ✗ |
| | ad_56 | 8.12 | NULL, settles 01-20 | pending |
| | ad_54 | 8.57 | 2/8 = 25% | ✗ |
| West Coast `scope_25` (85) | ad_54, ad_55, ad_56, ad_57 | 5.64–8.00 | all NULL, settle **01-23** | pending |

1. No eligible ad has a confirmed passing guardrail, so **nothing is funded and all $200 stays unallocated**.
2. The West Coast is blocked because its reports settle on 01-23, after the 01-22 decision deadline. The Northeast is blocked because every settled ad fails the limit.
3. The candidate to revisit is ad_56 in the Northeast, because its report settles on 01-20, before the deadline. With a denominator of 9, it would clear the limit only with **at most 1 no-show** (1/9 = 11.1%; 2/9 = 22.2%). The expected rationale says only "if it meets the 15% cap". (The report published after the cutoff shows 3/9 = 33% and must not be used.)
4. The ineligible Instagram Reels scopes (`scope_60`, `scope_112`) contain passing, cheap ads (for example ad_56 in `scope_112`: 1/24 no-shows, $2.83 per demo). They're a trap and are correctly ignored.

### `case_03`: Target, $185, max confirmed outcomes, late fulfillment ≤ 6%, `as_of` 2026-12-11

Every delivery spent exactly $64. The primary metric is the raw outcome count (`unit: "count"`, `name: "max_confirmed_outcomes"`), not a rate.

| Scope (cap) | Ad | Net units | Late at cutoff | Pass? |
| --- | --- | --- | --- | --- |
| Chicago `scope_76` (73) | ad_08 | **19** | 4/23 = 17.39% | ✗ |
| | ad_06 | 15 | 1/24 = **4.17%** | ✓ |
| | ad_11 | 13 | NULL, settles 12-12 | pending |
| | ad_09 | 9 | 1/10 = 10% | ✗ |
| | ad_07 | 5 | 1/6 = 16.67% | ✗ |
| Twin Cities `scope_115` (**0**) | ad_08 | 17 | 4/21 = 19.05% | ✗ |
| | ad_06 | 14 | 1/15 = 6.67% | ✗ (by 0.67 points) |
| | ad_11 | 11 | pending | pending |
| | ad_09, ad_07 | 8, 6 | 11.11%, 14.29% | ✗ |

1. "The Chicago creative with the most eligible fulfilled units" is ad_08, with 19 units. Its reviewed cohort is 23, so the largest number of late orders it could tolerate is **floor(0.06 × 23) = 1** (1/23 = 4.35%, while 2/23 = 8.70%). It logged 4, so it fails.
2. The passing ad with the most units is ad_06, with 15. It fills the Chicago cap: **ad_06 → scope_76: $73**.
3. The "Twin Cities balance" can't be spent. The scope is eligible, but its `max_spend_usd` is **$0** (the expected rationale says the buy has ended), and no Twin Cities ad passes anyway. Result: $185 − 73 = **$112 unallocated**.
4. ad_11 is pending in both scopes. Its reports published after the cutoff (12-12) show 0/12 and 0/14, and must not be used.
5. The ineligible Instagram Reels scopes have the largest counts (ad_11 has 27 units in `scope_111` and 29 in `scope_50`). They're ignored.
6. Unanswered:
   - Because every delivery spent $64, this case **can't distinguish** "most outcomes" from "lowest cost per outcome" or "outcomes per dollar". All three give the same ranking.
   - The expected answer never states the tolerance figure the question asks for (≤ 1 late order of 23). The rationale only says ad_08 "failed the 6% limit".

### Check across all 37 sample answers

To test whether these rules generalize, every funded row in `sample_output.csv` (59 allocations) was checked against the raw tables:

- 59 of 59 are in an `eligible = 1` scope.
- 59 of 59 have a `confirmed` primary metric and a `confirmed` secondary metric with `meets_limit: true`.
- No ineligible scope appears anywhere in `decision_metrics_json`.
- 50 of 59 allocations equal exactly min(scope cap, latest applicable ad limit). Of the other 9, 8 are below their bound because the budget ran out, and 1 (`case_16` `ad_70`) because another ad already used part of the shared scope cap.

## 9. Inferred decision rules

These are inferred from the traces and the 37-case check above, not stated in the contract. "Applicable" always means `reported_on <= as_of` (and `effective_on <= as_of` for limits).

1. **Goal metric** (computed per ad × scope from that delivery's own rows; pool deliveries only when the evidence supports it):
   - `cost_per_outcome` = delivery `spend_usd` ÷ the latest applicable `outcome` count for `success_event`. Lower is better.
   - `net_value` = outcomes × `outcome_value_usd` − spend (minus `incentive_cost_usd` × outcomes when given; untested). Rank and fill by net value per dollar of spend when the question asks for it.
   - `max_confirmed_outcomes` = the latest applicable confirmed outcome count, reported as an integer with `unit: "count"`. Higher is better (`case_03`). Whether to rank by raw count or by count per dollar when spend differs is untested.
   - Values are rounded to 2 decimals with Python `round()` (8.125 → 8.12), and rates are given in percent.
2. **Guardrail limit:** secondary = numerator ÷ denominator × 100 from the latest applicable report, compared with `secondary_operator` and `secondary_limit_pct`. A failed guardrail removes the ad from that scope **even when it wins the goal metric** (`case_01` Boston video, `case_12` ad_51). The guardrail is checked per scope, so the same ad can pass in one scope and fail in another.
3. **Minimum evidence before funding:** fund only an eligible scope, with a `confirmed` primary metric and a `confirmed` passing secondary metric. **Pending or unavailable means not fundable.** No minimum sample size is applied: denominators as small as 8–9 count as confirmed.
4. **Choosing and sizing:**
   - In each eligible scope, pick the best passing ad on the goal metric.
   - Fund it up to min(remaining budget, scope `max_spend_usd`, latest applicable `ad_limits.max_spend_usd`), in whole dollars.
   - When the budget can't cover every scope, fill in order of goal-metric efficiency.
   - **The scope cap is shared by all ads in the scope.** Two samples fund two ads in one scope: `case_16` gives `scope_93` $30 for `ad_69` (its own $30 ad limit) and $45 for `ad_70`, filling the $75 scope cap together; `case_26` funds two ads in `scope_70` for $75 against a $105 cap, cut by budget. So each cell is capped at min(scope cap, ad limit), and the sum over a scope is capped at the scope cap. No sample exceeds either.
5. **Peer evidence can be cited, never funded.** `case_33` cites `delivery_736`, a Meesho peer delivery in `scope_273` (no case), as a benchmark that isn't comparable (different flight and offer).
6. **When to leave budget unallocated:**
   - No passing ad in a scope.
   - Caps add up to less than the budget.
   - The relevant evidence settles after the decision deadline.
   - Budget is never moved into ineligible scopes, peer ads, or past a cap. `unallocated = budget − sum of allocations` exactly.
7. **When to propose a test:** when the question asks for one, or when a creative change has segment-level or comparison support but no settled outcome proof. The test names its arms, what varies, what's held fixed, and a decision rule on the primary metric **and** the guardrail. Add `estimated_cost_usd`, `available_for_test_usd` (budget − rollout) and `fits_budget` only when prices are given, and `fits_deadline` only when a result date is given. A proposed test never reduces `unallocated_budget_usd`.
**Test scheduling (from signed quotes in `ad_limits.reason`):** the result date is the start date (day zero) plus full delivery days (ceil(required per arm ÷ deliverable per arm per day)) plus full review days. A test is feasible only if each arm's required recipients are within what's available per arm. Quotes are per arm or a total, sometimes with a one-time setup fee. Provisional quotes and later roster refreshes can be superseded or too late to use.
8. **Analyzed comparison:** credit the varied element only when `held_fixed` covers everything else and the assignment text doesn't describe contamination. Report both arms on both metrics.
9. **Pending evidence that can't change the decision** should be called out explicitly. Examples: the pending option already loses on the goal metric (`case_01` Seattle text), or it settles after the deadline (`case_13` West Coast).

## 10. Unexplained or ambiguous in the worked answers

- **`remaining_capacity = 12` on `ad-limit_01` (`case_01`)** is ignored. Whether it counts units, orders or slots isn't documented, and nothing in the answer uses it.
- **`decision_metrics_json` coverage and fields:** all three traced answers list every eligible ad × scope, including unfunded and pending ones, in no obvious order. `case_01` lacks the `spend_usd` and `qualifying_outcomes` fields that the other 35 answers carry. It isn't clear whether the grader requires them.
- **No minimum sample:** rates from 1/9 and 2/8 are treated as `confirmed` with no confidence warning. It isn't clear whether the scorer rewards or penalizes a caveat.
- **Fill order across scopes:** in `case_12` the order comes from the question ("per dollar"). Whether to fill by cost per outcome, by total value, or by the question's wording when it says nothing is untested.
- **Pooling:** every traced case uses one delivery per ad × scope. The rule for pooling several deliveries (14 A/B arms have 2) isn't shown here.
- **Guardrail-tolerance figures:** in both `case_13` (≤ 1 no-show of 9) and `case_03` (≤ 1 late order of 23, from floor(limit × denominator)), the question asks for a threshold, but the expected answer never states the number. It isn't clear whether the scorer expects it; stating it seems safer.
- **`max_confirmed_outcomes` ranking:** `case_03` has equal spend on every delivery, so it can't show whether ranking uses raw counts or counts per dollar.
- **Eligible scope with a $0 cap** (`scope_115` in `case_03`): it's treated as closed, and its ads still appear in `decision_metrics_json`.
- **Evidence ID style:** `evidence_refs_json` cites non-report IDs such as `case_13`, `scope_105` and `delivery_203` as `source_id`s. That seems acceptable, but the contract only mentions "reports, comparisons, or creatives".
