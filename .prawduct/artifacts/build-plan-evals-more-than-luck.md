---
artifact: build-plan
version: 1
scope: evals-more-than-luck
branch: evals/more-than-luck
base: evals/main
last_validated: 2026-12-24
governed_by:
  - artifact: owner-rulings
    dispositions:
      - "2026-12-24, 'shown' promises more than luck on the cases tested; 'safe to switch' keeps the stricter test -> this plan builds it"
      - "2026-12-24, over 10% luck reads 'no clear difference' with the figure beside it -> conforms"
      - "2026-12-24, simulations run by choice, no committed certificate -> conforms: claims are counted on demand; small seeded checks run in every suite"
      - "2026-12-24, a pass rule declared late is disclosed -> conforms: it stays a disclosure"
      - "2026-12-22, the bands (under 1%, 1 to 10%, over 10%) -> conforms: the edges do not move; the figure they read does"
      - "2026-12-22, automatic decisions keep the strict test -> replaced for better and worse by 2026-12-24; kept for every claim of safety"
      - "2026-12-15, the control-against-itself check is one Holm family across aspects -> conforms: the family stays, its test sharpens (Chunk 03)"
      - "2026-10-23, arms run apart are one experiment -> conforms: they are called, with one clause saying what the call assumes"
      - "rendered pages go to the owner before a merge -> conforms: Chunk 08"
  - artifact: project-preferences
    dispositions:
      - "tests are contracts -> conforms: only tests that pin a rule the owner changed move, each citing the ruling (listed below)"
      - "a failure reaches the caller or is recorded -> conforms: no new handler"
      - "no public name exists for a test; a new public name has a src caller -> conforms: the rule lands in the commit that calls it"
      - "an API addition ships in a minor bump -> conforms: no version is touched here"
      - "an evals-only branch runs packages/evals and tests/enforcement -> conforms"
partition: "Chunks 01 and 02 serial, one builder. Then 03, 04, 05 and 06 may run side by side on the files each names. 07 after them, 08 last by the integrator."
---

# Build plan: "shown better" and "shown worse" mean more than luck

## Goals

Today a report says "shown better" or "shown worse" only when a test that holds for every possible pattern of case results says so. At 20 cases that
test is blind to any gap under about 40 points. The owner changed the promise on 2026-12-24.

**What "shown" promises now.** The gap is more than luck on the cases tested. If the versions behave alike, at most 1 campaign in 20 shows any false
"better" or "worse". The page says in one sentence that it can miss a kind of case the bank lacks.

**What does not change.** "Safe to switch: no worse than the margin", floors and guardrails keep the stricter test. Floors and guardrails keep their levels too; with no plan of looks a margin now pays for each look, as a call does. A gap luck would
give more than 10% of the time still reads "no clear difference".

**What it buys, in simulation, 20 cases run 6 times each.**

| A true gap | One question | Five rows | Nine rows | Nine rows, first read, no plan |
|---|---|---|---|---|
| 24 points, 60% to 36% | 93% called | 78% | 68% | 57% |
| 24 points, 90% to 66% | 99% | 94% | 89% | 81% |
| 10 points, 26% to 16% | 39% | 20% | 12% | 7% |

So it opens the band from about 15 to 30 points. It does not find 10 points at 20 cases: that takes about 60 to 115 cases. With nothing differing, nine
rows show a false call in 1.7% of campaigns.

The rule was checked independently on 2026-12-24. That report quotes private evidence, so it is kept outside this public repo. Every rule and simulated
figure this plan needs is restated here.

**Priorities.** High: a call is wrong at most 1 campaign in 20, and the words, the interval, the verdict and the gate never disagree. High: the
smallest design that does it. Medium: a reader always gets a number and a next step. Low: finding every small gap.

## The rule

One new module owns it: **new** `packages/evals/src/threetears/evals/analysis/shown.py`. It takes the campaign's deciding rows and returns, for each, one
figure, a call and an interval. Nothing else turns a gap into "better" or "worse".

1. **The row.** One deciding reading, one candidate, one aspect. Its value is the candidate's pass share less the control's, per case both ran.
2. **The row's own luck.** `luck.luck_p`, the exact paired sign-flip, two-sided. Rows it is not licensed for bring their own p (next section).
3. **The read's share.** Each read of an aspect may spend part of the 5%. A plan of L looks gives each 1/L, and nothing after the L-th. With no plan, read
   j gets 1/(j(j+1)): a half, a sixth, a twelfth. The shares never add to more than one, so there is nothing to forget.
   Owner: `significance.read_share(planned, taken)`, beside the counting that exists (`aspect_looks`, `Looks`).
4. **The figure.** Divide each row's luck by its read's share, then correct by Holm over every deciding row of the campaign. The result says how often luck
   alone would give a gap this big somewhere among the rows this campaign decides on, however many times it was read. One number, always read against 5%.
5. **The call.** At or under 5%: "shown better" or "shown worse", the way the average points. Otherwise no call.
6. **The interval.** The same test turned around: every gap it does not reject at 5% x the read's share / the rows not called (5% x the share when every row is called). It excludes zero exactly
   where the row is called: 0 contradictions in 30,000 simulated campaigns. Reading each row at its own Holm step contradicts in 25. `luck_range` takes the level as an argument.
7. **What holds a call back.** Uneven repeats (`luck_misled`); trials not read or failed, counted at both ends of the claim; too few cases that differ; a run that feeds the row and has not finished. A held-back row
   stays in the family with a luck of 1, so dropping it never helps another row.
8. **The family is fixed from the start.** It holds every row the campaign has declared, results or none: each aspect by each version named or ever launched. A row counts at a luck of 1 while it has no
   result, and after its run is archived or taken out. Holm's figure for a row only falls as other rows' lucks fall, so what is called while others stand at 1 is still called at the end.

`[DECISION: the family is fixed from the first read | over the finished rows alone, null campaigns read after every arrival call something in 8.9%, 10.9% and 13.2% at 3, 5 and 9 rows; fixed, 5.0% at each, the same as one read at the end (40,000 campaigns each) | user can veto]`

`[DECISION: under a plan in force, an aspect or a version nobody declared before the campaign's first readable comparison is called nothing and is not in the family, so it moves no other row. The page shows its numbers, says why and names the free remedy: name it before the first result, or put its runs and the control's in a campaign of their own. One whose launch began before then, or that a stopped launch had still to run, is not late | user can veto]`

`[DECISION: with no plan, one that comes later joins the family as it arrives, and is not a look | counted as a look, a 24-point drop is called in 33% of campaigns instead of 75% at five arrivals | user can veto]`

`[DECISION: such a campaign's page states the most it can call by luck, in place of a flat 5% | 5% x L/(L+1) x the sum, over arrivals, of (rows that arrived / rows held once they had), where L is the most looks any deciding row has had. A union bound, so it holds for any batch sizes and any L when the versions behave alike, which is what the sentence says. The page prints the larger of 5% and that, rounded up, and one clause says why where it passes 5%. Where an arrival has no recorded time, the level is said not to be shown | user can veto]`

`[DECISION: a late row is claimed nothing at all | within no margin, no equivalence, no held floor, no held guardrail, the same as a row that waits; a broken floor or guardrail still warns | user can veto]`

`[DECISION: an archived run, finished or not, counts as one that left at no known time | when it was archived is not stored, so its results are taken to have been compared: archiving never frees a row to be called | user can veto]`

`[DECISION: a campaign past its plan of looks on any aspect is neither promoted nor kept | nothing on it can be called worse, so nothing shown worse says nothing; the promotion read is "undecided", says the plan is spent, and asks for a new campaign | user can veto]`

`[DECISION: a row is called only when every run that feeds it has finished, the version's and the control's on that aspect. Until then it counts at a luck of 1 and shows its numbers, with no word, corrected figure or interval. "Within the margin", an equivalence, a held floor and a held guardrail wait too; a broken one still warns. The headline keeps its own rule | user can veto]`

`[DECISION: a launch stopped for any reason and taken up again is one look | nothing is called of a launch still to finish, so its two halves were never two reads. A new launch, a re-judge and a re-measure are looks; so is taking an unfinished run out where it feeds a row that remains, and not where it was the whole version | user can veto]`

`[DECISION: lost trials hold back every yes/no row that decides, a check's among them | the values shown for a check still leave them out | user can veto]`

`[DECISION: divide by the read's share, not lower the level | same calls as "Holm at 0.05/L or 0.05/(j(j+1))", but one figure is read against 5% at every read, so the bands, the verdict and the gate cannot part | user can veto]`

`[DECISION: each aspect is read at its own count of reads | a row's luck moves only when its own aspect is read again, and the shares sum to one row by row, so the bound holds; it also settles a campaign whose aspects declare different plans | user can veto]`

**Where it runs.** `bundle/assemble.py` `assemble_aspects` already gathers every aspect to correct the control-against-itself checks. The rule runs at the same place, and in
`assemble_context_bundle` for a campaign of one aspect. An aspect of several assembled alone makes no call and says why. Only the bar proposals read one that way, and they hold no contrast.

**A pass rate is one row, read once.** Today a contrast and the campaign's reading each correct it their own way. `campaign_readings.py` stops deciding better or worse and copies the
row's call. A choice with no control goes through the same owner: every pair on every aspect is one family.

### Who takes which test

| Reading | Better or worse is decided by | What the page says |
|---|---|---|
| Pass rate, yes/no check, pass/fail judged dimension, accuracy; same cases both sides | the sign-flip | "Shown worse", or a band word on the figure |
| The same, on different cases each side | the stricter test for unpaired arms, as today | "The two versions ran different cases, so this row is read by the stricter test." |
| A score or share on 0 to 1 that is not yes/no, a share of claims included | the stricter test, as today | "Read by the stricter test." |
| Cost, time, a 1-to-5 score | the t test, as today | "Read by a t test, which a few very large cases can mislead." |
| No worse than a margin, equivalence, a floor, a guardrail | the stricter test, as today, outside the family | the words it has today |

The first four kinds sit in the one family when they decide. Holm needs only that each p is valid, not that they come from one test, so on a cost or 1-to-5 row the 1 in 20 is as good as the t test is there. The sign-flip was
not checked on costs, scores or unpaired arms, so nothing here says "costs less" by it.

**A correction to the brief.** Costs and 1-to-5 scores do not have the bounded test today. `comparisons.py` reads them by the t test and uses the bounded one only where the values do not vary.
Moving them to the bounded test would make them blinder, and nobody asked for that.

**Outside this plan.** The run history, the two-run compare, the frontier, judge drift, blind reads and the report writer's pairwise preference keep their tests. Some of them say "shown better". Their test is the
stricter one, so the words stay true there. A campaign that decides on a report writer's promotion is a campaign and follows the new rule.

### What a campaign is decided on

- **Declared primary readings:** those readings, for every candidate, on their aspect.
- **None declared:** each aspect's pass rate (or the one check it repeats). If the question names cost, speed or reliability, the readings on that axis decide too. An aspect with no pass
  rate is decided on the readings its question asks about, as today, and one that asks nothing either decides nothing. Owner ruling, 2026-12-24 (question 1).
- **A primary named after the results:** the aspect's family becomes every reading it could have been picked from. The page names it. Read alone, a late pick from 14 is
  falsely called 32% of the time; corrected, 1.8%. The rule "said, not demoted" was affordable only while the test spent nothing.
- **An aspect that asks no question** is in the family on its pass rate, which can be "shown better" or "shown worse" as any other; every other reading there is a lead. (This said that it keeps its "a lead" mark. By the ruling of 2026-12-24 a campaign that declares nothing is decided by each aspect's pass rate.) It is read both ways: with one two-sided figure, hiding a drop would hide what was found.
- **Everything else is a lead.** It keeps its gap, its own luck as a number, its own range and the line that counts how many would look unlikely by chance. It has no band word,
  no corrected p and no verdict, exactly as a quick comparison's secondary readings are today. The gate never reads it.

### How it meets what landed since the check

- **Trials failed or not read count at both ends.** `luck_read` already gives the larger luck and the covering range, and calls no direction where the two ends disagree. The rule reads
  that. A call must survive the lost trials counted against it.
- **A measure with no declared range makes no claim for a side that failed trials.** That refusal comes first. The row stays in the family with a luck of 1.
- **An undecided guardrail fails its gate.** Guardrails are not in the family and do not change.
- **The certificate gates nothing.** So a blind rule must turn an ordinary test red. Small seeded checks, power floors included, run in every suite. The large counts run by choice.

## The quick path

A quick comparison is read again after every few cases, so it cannot pay per read. It keeps a running score. A drop of 24 points at 20 cases is decided about 0% of the time today when the question
leans "better", and 10 to 15% with no lean.

- **The new bet.** On each case, bet on which way it falls, staking more where the gap is bigger: `tanh(size x |gap|)` for sizes 1/4, 1/2, 1, 2, 4, 8 and 16, both ways, mixed evenly. It is fair whenever the two versions
  behave alike on each case, so it may be read after every case. Read after every case to 100, it decides falsely in 1.7 to 3.7% of campaigns, for one candidate and for three with the bar times the candidates. It decides
  that 24-point drop 73% of the time from 60%, and 89% from 90%, on 20 cases of six runs.
- **One evidence figure** serves the advice (3), the word "strong" (10) and the decision (20). With several candidates the advice and the decision need that many times more.
- **No lean on these rows.** `[DECISION: mix both ways evenly whatever the question asks | leaning "better" catches the 24-point drop from 60% 48% of the time, evenly 73%; the lean is also why strong evidence can sit beside a weak p; a gain gives up about as much | user can veto]`
- **Its interval** is the bet turned around for each possible gap, built and measured in Chunk 06 (figures under "What building Chunks 05 and 06 settled").
- **The exit code.** `strong-evidence-worse` is no longer raised on a row the new bet reads: the verdict now catches what it was added for. A scored primary stays on today's
  bet, where the token still does real work, so it stays there with its bar times the candidates. Without that, identical versions read after every case fail 6.6, 11.7 and 15.9% of builds for one, two and three candidates.
- **If it fails its counts,** quick comparisons stay on today's bet with the corrected token, and the guide says they are blinder than a campaign. The other chunks do not wait on this one.
- Margin questions keep today's bet for "no worse than".

## The rerun size

A pass-rate row that is not shown says how many cases would settle it, sized for the rule that will judge the rerun:

`cases = 1.1 x the paired t test's size`: the fewest cases at which a paired t test at `a` finds `gap` four times in five, where `a` is 5% x the read's share / the deciding rows, `sd` is the spread of the per-case gaps and `gap` is today's gap.

The 1.1 is what the sign-flip loses to that test on shares of a few runs. The plan first said 1.1 times the normal test's size, `((z(1 - a/2) + 0.84) x sd / gap)^2`, which is far short where a gap takes few cases ("What building Chunks 05 and 06 settled").

- The line says which read it sized. A campaign that can be read again gets the total for its next read, today's cases included ("N cases in all"). One whose plan is spent gets a fresh campaign's size, with one look declared.
- `separation.py` owns the arithmetic. The settle keys, the contrasts table and the launch pre-flight read it.
- Sizes for a margin, a floor or a bar do not change. Rows read by another test keep that test's size.
- The launch pre-flight states the smallest gap in the pass rate the launch could show, so someone about to run 20 cases learns what 20 cases can see. It knows the arms and not the campaign, so it says what it takes: a first look with none declared, decided on the pass rate alone.

## Stored analyses and reports

Fingerprints cover the evidence, not the rule, so they do not move. The shapes do, and that is what keeps an old result from being read by the new rule in silence.

| Stored thing | Today | After | What happens to an old one |
|---|---|---|---|
| An aspect's bundle, `AnalysisContextBundle.schema_version` | 66 | 67 | Refused: "generate the analysis again" |
| The campaign bundle, `CAMPAIGN_BUNDLE_SHAPE` | 4 | 5 | Refused, same words |
| A report's frozen input | `report-input/1` | `report-input/2` | Refused: "freeze again" |
| A report document | version 15 | 15 | It reads its frozen input, so it is refused through that |
| A printed page | | | Stays as printed, with the definition it was printed under |
| Runs, results, campaigns, a person's recorded call | | | Unchanged. Nothing needs running again |

What the new shapes must answer without recomputing: which rows decided the campaign and how many; each row's own luck, corrected figure, call, interval and level; which test read it; which read this is, of how many
planned; which reading was named late; what held a call back. `AspectReading`'s separate gain and drop figures become one interval, level, p and corrected p, as `PairReading` already has.

How many looks an aspect had is in the frozen input's digest and not in the bundle's `v3:` evidence fingerprint. A look counted later with no new evidence (a run recorded late) can move a call and leave that
fingerprint as it was.

## What each reader sees

| Reader | Change |
|---|---|
| **Page one** | Calls appear for gaps of 15 to 30 points at 20 cases. Each quality row's words and range come from the one figure. "How sure" gives the figure of the row the call turns on, how many comparisons it was read among, the read if it was not planned, and what is not shown. "20 cases, each run 6 times" (never "120") stands there where one version is compared, and over the table where several are. The cost line gives its luck as a number: it is not a deciding row |
| **The one sentence** | "A gap is shown when its luck is 5% or less: if the versions behaved alike, at most 1 campaign in 20 would show any. With 20 cases, a kind of case rarer than about 1 in 7 may be missing, and this cannot speak for it." Where versions ran at different times and the control was not run twice, it adds: "It assumes nothing else changed between the runs." Where comparisons were added with no plan, it gives the higher rate and why |
| **What "luck" means** | One clause more: "...at least this much, on at least one of these 9 comparisons" |
| **The full results** | Deciding rows first, with the figure; leads after, with their own luck and no word. "The stricter test calls no difference" goes from better-or-worse rows and stays on margin rows. A row not shown gives its number and its next step |
| **Between 5% and 10%** | Reads "likely" and is not shown. The approved bands stay; the line above says "shown" starts at 5% |
| **A drop inside the margin** | "Shown worse, within the margin". Both facts, each by its own test |
| **Too few cases** | "Too few cases to decide", never "no difference": under 9 differing cases for nine rows on one declared look, 10 with no plan |
| **The quick print** | Same shape. A clear drop is now decided where it used to say "proof pending". The advice and the decision read one figure |
| **The gate** | Exit 4 on `regressed` for a drop it used to miss. It reads the verdict and nothing else. Tokens and `--fail-on` names stay |
| **The analyst's instructions** | A finding on a deciding row uses the corrected figure's word. A lead is cited by its number and called a lead. The editor blocks a page that calls a lead "shown", or leaves out the one sentence |
| **The guides** | `measuring-soundly.md` drops "There is no correction across candidates" and "said, not demoted" for a late primary, and gains what "shown" promises, how reads are paid for and how to declare what decides |

Two gate cases need saying.

- **A drop that is shown, and shown to be inside the margin the campaign accepted, does not fail a build.** The row's verdict is then the margin's own, so the gate still reads one verdict, and the page says both facts. A drop shown and not shown inside the margin fails. Owner ruling, 2026-12-24 (question 2). "Not shown inside" is `within_margin` false on the row; `campaign_readings.margin_open` says whether the
  margin's own test left it open or found it broken.
- **A look past the plan calls nothing**, so a gate that failed at the planned look can read "undecided" after more cases are added. It prints that the plan is spent and what to run instead, and never says it passed.

## Tests

### What replaces a contract that changes

Each edit cites the 2026-12-24 ruling in the test. The tests are under `packages/evals/tests/`.

| Test | Pins today | Becomes |
|---|---|---|
| `test_luck_decides_nothing.py` | no module that decides reads luck | **new** `test_what_each_test_decides.py`: only `shown.py` decides on luck; floors, margins, guardrails and stopping rules never reach it |
| `test_campaign_readings.py` | gains and drops corrected apart, per candidate (`test_two_candidates_do_not_share_a_family` among them); worse means past the margin; an unasked aspect is never worse | one family over the campaign; worse is against zero and the margin is its own reading. Its floor and margin tests stay |
| `test_rate_contrast_bounded.py`, `test_engine_fixed_count_bounded.py` | a rate contrast is called by the bounded test | paired rates by the sign-flip; the bounded test's own exactness, unpaired arms and margins stay |
| `test_multiple_comparisons.py`, `test_simulated_multiple_comparisons.py`, `test_boolean_contrasts.py` | one family per aspect over every asked reading; each interval at 1 - 5%/rows | one family per campaign over the deciding rows; one level per read |
| `test_primary_readings.py` | a late primary still decides alone; leads are corrected on their own and get verdicts | corrected over what it was picked from; leads have no verdict |
| `test_looks.py`, `test_simulated_looks.py` | with no plan every read is at 5%, and a caveat says so | each read spends its share. The counting tests do not change |
| `test_rerun_size.py`, `test_rerun_sizes_deliver.py`, `test_analyst_settle_reach.py`, `test_analyst_settle_pass_rate.py`, `test_power_preflight.py` | a pass-rate size is for the stricter test | sized for the rule that judges it. Line and floor sizes stay |
| `test_typed_verdicts.py` | strong evidence of worse fails a default gate on any quick primary | on rows today's bet still reads, times the candidates; a drop inside its margin does not fail |
| `test_quick_results.py`, `test_quick_margins.py`, `test_rereadable_bet.py`, `test_advice.py`, `test_small_n_read.py` | the leaning bet decides a quick yes/no primary | the even bet on each case's direction. Scores and margins stay |
| `test_aa_check.py`, `test_simulated_aa_check.py` | the control against itself is read by the bounded test | by the rule that calls arms; over the readings that decide; one family for each arm set up twice, and its "met", stay |
| `test_campaign_scorecard.py`, `test_scorecard_baseline.py` and the other page tests listed under "Chunk 04, as built", `test_page_one.py`, `test_doc_first_screen.py`, `test_code_page_luck.py`, `test_luck_words.py`, `test_luck_on_written_blocks.py`, `test_luck_range.py`, `test_luck_withheld.py`, `test_presentation_one_reading.py`, `test_analyst_facts.py`, `test_analyst_skill.py`, `test_analyst_separation.py`, `test_report_input_build.py` | today's words, or luck uncorrected beside a stricter verdict | the one figure and the new sentences |

Goldens and frozen fixtures move with the shapes, by a migration script as the last bump had: `fixtures/report_inputs`, `fixtures/report_docs`, `fixtures/looks_pages`, `fixtures/hot_path_oracle`, `fixtures/writer_cases`.

**These must not change,** and a red one stops the build: `test_simulated_switch.py`, `test_floors.py`, `test_guardrails.py`, `test_simulated_guardrails.py`, `test_simulated_equivalence.py`, `test_evidence_fingerprint.py`. A fixture's shape
number may move in them; an assertion may not.

**These keep their contract while a figure in them may move:** `test_unknown_passes.py` and `test_unread_readings.py` (no call is won by trials nobody read), and `test_shape_move_moves_no_digest.py` (its pinned digests cover the
corrected p's, so they are taken again; its other contracts stay).

About 90 test files read a better-or-worse outcome somewhere. Where one moves only because the new rule sees the gap, it is updated with the ruling cited, one by one. A move with any other cause is a defect in the build.

### New tests that run in every suite

**new** `test_shown_rule.py`: the rule on hand-worked rows. Every hold-back. Called exactly where the interval excludes zero. Each kind of row by its own test. A spent plan. Two aspects at different reads.

**new** `test_shown_rule_delivers.py`: fixed seeds, a few hundred campaigns a cell, 20 cases x 6. The first five rows of the table are counted on the arithmetic the product calls rows by, which one test holds to stored
campaigns row for row. The three reads of a campaign as it grows go through the bundles.

| Check | Must hold | Simulated |
|---|---|---|
| Nothing differs, nine rows, at 5%, 50% and 95% | any call in at most 5% of campaigns | 1.7% |
| 24-point drop from 60%, nine rows, one declared look | called at least 60% | 68% |
| 24-point drop from 90%, the same | at least 85% | 89% |
| 24-point drop from 60%, first read, no plan | at least 50% | 57% |
| Five reads with no plan, nothing differing, one row | a call by the fifth in at most 5% | 2.0% |
| Five declared aspects read as each finishes, nothing differing | any call at any read in at most 5%, and none lost later | 5.0% at most |
| One launch read after each case from the sixth, nothing differing | a call in at most 5%, and none before it has finished | |
| Nine aspects nobody declared, no plan, read as each arrives, nothing differing | any call at any read in at most 5% | |
| Quick: identical versions read after every case, one and three candidates, cases run 6, 3 and 1 times | ever decided in at most 5% | 1.7 to 3.7% |
| Quick: 24-point drop from 60% at 20 cases, one candidate, 6 runs a case | at least 65% | 73% |
| The same, 3 runs a case | at least 34% | 39% |
| The same, 1 run a case | at least 14% | 18% |
| The same at 100 cases, 1 run a case | at least 65% | 72% |

### What `certify_stats.py` counts when it is run

In `stats_certificate.py`, on the product's own path. Claims on a rule that is gone are retired by name in the change record; claims on margins, floors and guardrails stay.

1. **Nothing differs:** any call at most 5%, for 10 to 100 cases, 1 to 10 repeats, rates 2 to 98%, cases alike and differing, one to three candidates.
2. **It can call:** the power floors above, with intervals.
3. **Reads:** a plan in fixed batches; a plan with the page's own data-sized top-up (4.6% [4.3, 5.0] simulated, so measured and never called a theorem); no plan, to 24 reads; a candidate added at the second read.
4. **The interval:** no contradiction with the call; coverage at its level when every case shifts alike.
5. **Hold-backs:** uneven repeats below the line; lost trials, failures lost included; a late primary.
6. **The limits, stated as measured:** a rare collapse by how rare it is and how many cases; the same average with one version's failures concentrated, near 90%; a version whose own rate wobbles between runs.
7. **The rerun size** calls today's gap 80% of the time, give or take 5 points.
8. **The quick bet** at most 5% ever, one to three candidates; its interval; how often each gate token fails a build of identical versions.
9. **The control against itself** by the new rule: a false alarm in at most 5% of campaigns.

The counts on real control-against-control runs grow as campaigns arrive. They are a record beside the claims, not a claim: no customer's data enters this repo.

## Chunks

**Landing condition.** `[DECISION: the branch lands whole, and Chunks 02 and 04 never land apart | Chunk 02 calls by one figure and Chunk 04 brings the words to it, so between them a page can say a band word its call does not have. No release and no pin between Chunk 02 and Chunk 07 | until 07 the guides still describe the old rule | user can veto]`

### Chunk 01: What a campaign is decided on

**Type:** change of rule, no new test. **Critic mode:** chunk.

- `packages/evals/src/threetears/evals/analysis/bundle/comparisons.py`: the deciding readings per aspect, a late primary's family, leads with no verdict (the secondary reading's shape).
- `packages/evals/src/threetears/evals/analysis/campaign_readings.py`: a pass rate outside its aspect's deciding readings makes no call. It can still read "within the margin".
- `packages/evals/src/threetears/evals/analysis/report_input_build.py`: leads reach the page as leads.
- The family's size and rows, in the disclosure the page prints.

Done when: `test_primary_readings.py` and `test_multiple_comparisons.py` hold the family for declared, undeclared, late, cost-asking and no-pass-rate campaigns, and the calls are still the stricter test's.

### Chunk 02: Shown means more than luck

**Type:** the rule and its wiring. It is the largest chunk and cannot be cut: a rule with no caller fails the enforcement suite, and contrasts that disagree with the campaign's readings would be worse than either. **Critic mode:** chunk, full goals.

- **new** `packages/evals/src/threetears/evals/analysis/shown.py`: the family, the figure, the call, the interval.
- `packages/evals/src/threetears/evals/analysis/luck.py`: `luck_range` at a level. Its contract is rewritten: what decides on it, and what never may.
- `packages/evals/src/threetears/evals/analysis/significance.py`: `read_share`; the sign-flip's row beside the bounded and t rows of measured error (`plan_kept`).
- `packages/evals/src/threetears/evals/analysis/bundle/assemble.py`, `bundle/comparisons.py`, `bundle/schema.py`, `campaign_readings.py`, `campaign_bundle.py`, `report_input.py`: rows gathered across aspects, calls written back, the three shapes moved.
- `packages/evals/src/threetears/evals/analysis/caveats.py`: an unplanned read is paid for now, so its caveat stops quoting an inflated rate and says how strictly this read was judged.
- The words that would now be false on any page: "the stricter test" on a row it no longer reads.
- `CHANGELOG.md` and `packages/evals/MIGRATIONS.toml`: hosts regenerate analyses and freeze reports again; which fields moved.
- **new** `test_shown_rule.py`, **new** `test_shown_rule_delivers.py`, **new** `test_what_each_test_decides.py`; the fixture migration script.

Done when: the every-suite table above passes for campaigns, each stored old shape is refused with its remedy, the "must not change" list is green, and breaking any one of the read share, the family, the lost-trials rule or the interval's level turns a named test red.

### Chunk 03: The guards

**Type:** change of rule. **Critic mode:** chunk. After 02.

- `packages/evals/src/threetears/evals/analysis/aa_check.py`: the control against itself is read by the rule that calls arms.
  `[DECISION: sharpen this check with the call | left on the stricter test it cannot see a gap under 40 points, so it would vouch for calls it could never have caught; the cost is a false alarm in at most 1 campaign in 20 for each arm set up twice | user can veto]`
  `[DECISION: it separates on the readings that decide, and a lead keeps its figures | corrected over the leads too, it stayed quiet on a gap that was called on a version beside it (7 cases of 20, one lead: 6.3% here, 3.1% there). Its claim of level stays corrected over every reading | user can veto]`
- `packages/evals/src/threetears/evals/analysis/gate.py`, `report/aspect/contrasts.py`: a shown drop also shown inside its margin does not fail; a spent plan says so.
  `[DECISION: which margin | on the pass rate, the drop the aspect accepts, where it accepts one; on any other reading, its measure's own margin | user can veto]`
  `[DECISION: a spent plan leaves every verdict of its aspect undecided at a gate, a held guardrail and a cleared bar among them | nothing worse could show there; what is breached or missed still fails | user can veto]`
- The strong-evidence token's bar times the candidates, whatever Chunk 06 finds. The page still grades one candidate's evidence on its own, so with two it may read "strong (13)" where the gate does not fail.

Done when: `test_aa_check.py` and `test_typed_verdicts.py` hold each case both ways.

### Chunk 04: One figure behind the words

**Type:** pages. **Visual change:** yes. **Critic mode:** chunk. After 02, beside 03, 05 and 06.

- `packages/evals/src/threetears/evals/analysis/report/luck_words.py`, `report/keys/luck.py`: the bands read the corrected figure on a deciding row; a lead has a number and no word; the one sentence, written once.
- `report/doc_page/strip.py`, `doc_page/compare.py`, `doc_page/words.py`, `report/verdict.py`, `report/campaign/scorecard.py`, `report/parts/full_results.py`, all under `packages/evals/src/threetears/evals/analysis/`: page one, "How sure", the scorecard, the full results. The scorecard's rule that "worse" means a broken floor goes.
- The analyst's fact list: a clear lead left unsaid is still a fact, named as a lead.
- The head of an interval column, "95% interval (adjusted for N comparisons)" (`_family_guarantee` in `report/aspect/contrasts.py`): 95% is what the calls are held to together, and no interval is at it. It gives the interval's own level in that place, "99.69% interval (adjusted for 16 comparisons)". The guides' explanation of the head follows (Chunk 07).

Done when: for every fixture page the word, the range, the verdict and the gate token agree, held by one test over all of them, and the pages have been rendered and looked at.

### Chunk 05: The rerun size

**Type:** arithmetic. **Critic mode:** chunk. After 02. It owns `_cases_to_decide` in `report/aspect/contrasts.py`; Chunk 04 leaves it alone.

- `packages/evals/src/threetears/evals/analysis/separation.py`, `report/keys/settle.py`, `packages/evals/src/threetears/evals/ops/lenses.py`.

Done when: `test_rerun_sizes_deliver.py` finds the printed size calls today's gap 75 to 85% of the time under the rule that judges it, for a next read and for a fresh campaign.

### Chunk 06: The quick path

**Type:** a new bet. **Critic mode:** chunk, full goals. After 02. Nothing waits on it.

- `packages/evals/src/threetears/evals/analysis/stats.py`: the bet on each case's direction, its evidence and its interval.
- `bundle/comparisons.py` (the primary family), `report/aspect/contrasts.py`, `packages/evals/src/threetears/evals/quick/result.py`, `quick/cli.py`.
- First step: count the bet and its interval on their own. If either fails, stop, keep today's bet, and record the counts.

Done when: the two quick rows of the every-suite table pass, the interval never contradicts a decision at the moment it is made, and the existing re-reading tests hold for it.

### Chunk 07: The instructions and the guides

**Type:** prose. **Critic mode:** chunk. After 03 to 06, so it describes what was built.

- `packages/evals/src/threetears/evals/analysis/analyst/skill/statistics.md`, `principles.md`, `editor.md`, `writing.md`, `charts.md`, and a ledger entry in `PROMOTIONS.toml` (unmeasured: a paid measurement is the owner's to start).
- `packages/evals/docs/measuring-soundly.md`, `reading-reports.md`, `design.md` (the rejected "one family over every candidate" is now chosen, with why), `concepts.md`, `ladder.md`, `serving.md`, `cost-and-budgets.md`, `judges-and-calibration.md`, `open-problems.md`, the generated `reference.md`, `llms.txt`.
- The guides' explanation of the interval column's head, to match what Chunk 04 makes it say: `design.md` (number rule 4 and its worked example), `reading-reports.md` ("A heading states…" and its excerpts) and `docs/eval-report-kit/GENERATOR.md`.
- A dated note at the end of `.prawduct/smalln-report.md` where it rejects the sign-flip. Its finding stands; the promise changed.

Done when: no guide or instruction states a retired rule, held by a check on the retired sentences, and the guides say in a sentence each what the promise does not cover (the risks below).

### Chunk 08: Counted, shown and reviewed

**Type:** verification. **Critic mode:** cumulative-final.

- `packages/evals/tests/stats_certificate.py`, `luck_nulls.py`, **new** `shown_nulls.py`: the nine groups of claims, counted once on the pool.
- `docs/testing.md`; the change record, with every retired claim named.
- The full evals suite and `tests/enforcement/`, once, on the merged branch.
- Rendered specimens for the owner: a call, no call with its next step, a drop inside the margin, a spent plan, a quick print. Made-up data only.

Done when: every claim holds or the page states the measured figure instead, the cumulative review has no blocking finding, and the owner has seen the pages.

## Risks

- **A kind of case the bank lacks.** If one version collapses on a rare kind of case, "better" is false up to 18% of the time for one question and 7% in a family of nine, at six runs a case. **Counted for Chunk 08, it is worse where each case runs more:** 31% and 15% at ten runs (20 cases, both pass 95%, a kind 1 in 20). More cases do not cure it. The one sentence is the guard, and the owner accepted this.
- **Runs that drift.** The same version 3 points off between runs is falsely called 8 to 13% of the time at 20 cases and 26 to 44% at 100, read alone. The guard is the control run twice, and the page says when it was not.
- **A plan with a data-sized top-up** holds by a thin margin: 4.6% [4.3, 5.0]. If the count goes over 5%, only plans in fixed batches are said to hold.
- **A candidate added after the first read, with no plan,** joins a larger family, but the earlier rows were read in a smaller one. The excess is small and it does pass 5% in larger campaigns (figures below). Under a plan it is called nothing, so there is no excess.
- **What a pass is, set after the results,** is a choice this rule does not correct for. The owner ruled it a disclosure, so the disclosure also says the 1 in 20 does not cover it.
- **An earlier call does not carry over.** A later read decides again on all the evidence, more strictly. The error bound holds and a clear drop only grows clearer, but a borderline call can lapse. The page of any second read says so. The store does not keep the evidence as it stood at each read (runs leave, results are judged again), so an earlier read cannot be rebuilt in general.
- **A floor and a row can part.** A floor is read alone and a row across the campaign, so a floor may read broken while its row is not shown. That needs a drop the stricter test already sees, so it should be rare; the page already says a floor is read alone.
- **The quick interval** is new work. Chunk 06 stops rather than ship it unmeasured.
- **Every host regenerates every stored analysis.** It costs no trial. A written report must be frozen again, and rewriting one is a paid run the host chooses.

## Where this departs from the check's rules

| The check says | This plan does | Why |
|---|---|---|
| Holm at the read's level | Divides by the read's share, reads at 5% | The same calls, one number everywhere |
| One read count a campaign | One an aspect | The bound holds row by row, and aspects may plan differently |
| "A call once made stands" | It stands in the report that made it | The evidence at an earlier read is not stored |
| Every deciding row's interval at one level | One level per read; the unpaired and 0-to-1 rows keep their test's own, at 5% x share / all rows | The bounded bet is tuned to its level before Holm runs. It can only withhold a call |
| The interval is always the test turned around | None where every case moved alike | There is no spread to turn around; the page gives the one amount |
| If no new quick bet, count every read | If it fails, keep today's bet | The check's own figures put the counted test behind today's bet by 60 to 100 cases |
| Drop the strong-evidence token | Drop it only where the new bet reads | Scored primaries stay on today's bet, which needs it |
| Silent on the lean | No lean | It doubles as the fix for strong evidence beside a weak p |
| Read the control's two runs first | And by the same rule | A check blind to 40 points cannot vouch for a call at 20 |
| The gate reads the verdict and nothing else | A drop shown inside its accepted margin does not fail | Question 2 |
| Rows outside the family take no band word | The same, page one's cost line included | It now reads as a number, a visible change to an approved page, so it is among the specimens |

## Questions for the owner

Both are answered: the owner said yes to each recommendation (rulings of 2026-12-24 in `.prawduct/owner-rulings.md`). Chunk 01 rests on the first, Chunk 03 on the second.

1. **When nobody says in advance which readings decide a campaign, what should decide it?** Every extra reading makes each one harder to call. A 24-point drop from 60% is called 93% of the time as the only question, 78% among five, 68% among nine. An undeclared campaign can hold dozens. *Recommended:* each aspect's pass rate decides, plus cost, speed or reliability if the question asks about them. Everything else is reported as a lead. The alternative keeps today's rule, where every reading on the asked axes decides, and at 20 cases such a campaign would seldom call anything.
2. **You said a drop of up to 10 points is acceptable. The new version is shown to be a little worse, and shown to be within those 10 points. Should the build fail?** *Recommended:* no. The page says "shown worse, within the margin", and the build fails only when the drop is not shown to be inside what you accepted. The alternative fails it, so accepting a margin would not stop a red build.

Open, from the review of Chunks 03 and 04 (P08):

3. **A campaign looked at more often than it planned can no longer call anything. Should a build that gates on it fail?** Today it does not: the gate prints that the plan is spent and exits 0, as it does for every undecided verdict that `--fail-on` does not name, so a job that reads only the exit code goes green. The alternatives are a token of its own for `--fail-on`, or failing by default.

## What building Chunks 01 and 02 settled

None of these changes what a reader is promised.

**What decides**

- `packages/evals/src/threetears/evals/analysis/bundle/deciding.py` is new and owns it. "Has a pass rate" means the aspect holds a check. One check that is the pass, case for case, carries the pass rate's row.
- A late primary is all or nothing: if any declared reading came after the results, the aspect is decided on every reading it could have been picked from. A declaration with no recorded time counts as late.
- An aspect that asks nothing and has no pass rate decides nothing.
- A plan of looks declared after the first result is not in force (as before), so such a campaign is read as one with no plan.

**The rule**

- **The interval's level** is 5% x the share / the rows Holm leaves standing, a held-back row among them. A cost, a time or a score is read the same way by its t test.
- **A row the bounded test reads** has a figure no smaller than its even part of the 5% gives. Without that, a figure could read under 5% beside an interval that reaches zero.
- **Every case moved by the same amount** gives a call and no interval, and a chart draws the row as a point.
- **A row held back** for uneven repeats, lost trials or failures shows no interval. Too few cases that differ gives the whole span.
- **`detectable_gap_strict`,** the gap the stricter test could find, is read at the level a margin is read at. That test decides margins and floors now, not better or worse, and Method says so.
- **A drop shown worse and neither inside nor past its margin** keeps its To settle row, and its reason says both parts (`campaign_readings.margin_open`). Question 2's answer makes that size the gate's next step.
- **The looks caveat.** A call has paid for its looks, so the caveat names one only where its level was not measured: past the plan, a short count, a t test under a plan of two with extensions sized from results, and five
  or more unplanned looks. A claim of "no worse" does not pay for looks, so it is always named past its plan or on a second unplanned look.

**Limits left as they are**

- **A re-judge or a re-measure is a look.** A campaign planned for one look and re-judged once is past its plan and calls nothing.
- Looks that were never recorded are read as the first look, and a count known to be too low is read as it stands. Either charges a read too little; the page says the count is short.
- The certificate's take-up claims now count a take-up as part of its own look. The certificate is stale until Chunk 08.

**Shapes and fixtures**

- The bundle shape moved once, in Chunk 02. A `v2:` fingerprint is still taken over shape 66, so the stored version-2 analyses verify with their assertion unchanged.
- `fixtures/report_inputs/migrate_bundle_shape_67.py` moved the frozen files. Each contrast keeps the verdict it was frozen with. A campaign's row takes its word, figure, interval and reason from that contrast, so a row the two had disagreed on changes its word. Rung 5's cases took new ids, so its recordings were filed again under them; nothing was sent to a model.

**Tests**

- `test_luck_decides_nothing.py` became `test_what_each_test_decides.py`. `test_shown_rule.py` and `test_shown_rule_delivers.py` are new.
- Of the files that must not change, one assertion did. `test_guardrails.py` held that on a quality question no judged dimension is a lead. Question 1's answer makes one a lead unless it is declared to decide, so the test now holds both. It is
  about leads, not guardrails, and no guardrail's reading moved. In `test_floors.py`, `test_guardrails.py`, `test_simulated_guardrails.py` and `test_evidence_fingerprint.py` a fixture now asks about cost, or declares what decides, or puts back what version 2
  held. Their other assertions stand.
- Every other edited test cites the ruling where a rule it pinned changed. Most declare one planned look, or expect a figure doubled by a first look with none planned.

## The reviews' round on Chunks 01 and 02

Two reviews found one blocker and eight warnings. The decisions on them stand under "The rule" (family, late rows, unfinished rows, take-ups, lost trials) and "Chunks" (landing). What building them settled:

**Which rows count**

- `packages/evals/src/threetears/evals/analysis/bundle/counted.py` is new and owns which versions count. A version is counted once, under one key, on every aspect of the campaign.
- An aspect with no comparison yet counts what its declaration says decides it: each declared primary, or the pass rate and one reading on each axis its question names. An axis may bring two readings, so once some aspect has been read such an aspect counts as many as the most any of them is decided on, declared primaries aside (those are exact). Too many counted early only withholds a call; too few would lose one later.
- A declared primary that no run ever carried counts too, and so does a comparison no test could read. So declaring a reading nobody measures makes every other one harder to call.
- An archive has no stored time. An archived run is read as taken out at no known time, so its results count as compared, and its count of looks as a lower one.
- A run that stopped holds its rows until it is taken up again, other runs of its version run what it left, or it is archived or taken out. The second is how a relaunch at a raised cap finishes a stopped one (`test_spend_ceiling_is_no_rig.py`, unchanged).
- The luck words follow: a row that waits, or came late, has no band word, and says why.

**With no plan, versions added one at a time pass 5% in larger campaigns.** Each arrival is read among fewer rows than the last:

| Nothing differs, no plan, read after each arrival, any call at any read | 3 | 5 | 9 arrivals |
|---|---|---|---|
| 20 cases x 6 (16,000 campaigns) | 3.0% | 3.6% | 4.2% |
| 60 cases x 6 (8,000; at nine arrivals 39,500) | 3.4% | 4.4% | 5.6% [5.4, 5.8] |
| The most it can be, by the decision's formula, rounded up | 4.6% | 5.8% | 7.1% |

The most it can be keeps rising: 9.0% at twenty arrivals. Simulated over eight settings of batch sizes and looks, it was never exceeded, and at one look it is tight (nine arrivals: 7.02% against 7.07%). The page states it, `analysis/shown.py` `called_at_most` owns it, and
`packages/evals/docs/open-problems.md` says what stays open.

**A run that began before the first read and finished after it is not late,** even where it was put in later. The count of looks reads such a run as its launch's on purpose, and lateness reads it the same way, so the two do not part.

**The page**

- The campaign's sentence on the 1 in 20 is said only where the test of every row it calls is shown to keep the plan, the t test's among them. Where a question, a control or a pass rule was set after the results it adds that the 1 in 20 does not cover that choice.
- "95% is the level the calls of better and worse are held to together" replaces "the intervals are read to hold together". Under a table of leads, none of which is called, it reads "95% is the level each lead's interval is read to hold", and with no plan of looks nothing.

**Frozen files.** `migrate_bundle_shape_67.py` now writes each row's reason in this build's words off the evidence beside it, and an input's row says what its campaign's says. An input with no such campaign beside it says no reason. Six held-out cases, the Kairo bundle, r5 and
two of rung 5's cases were moved again. One of rung 5's has recordings, so 2 turn files and 16 judge calls were filed under its new id, with nothing sent.

**Tests changed, and why**

| Test | Change |
|---|---|
| `test_looks.py`, `engine_take_up.py`, `test_engine_take_up_null.py` | a launch and its take-up are one look (decision above). The pinned pages call their two aspects as one campaign, as the product does. The two sentences above |
| `test_unread_readings.py` | a check's verdict waits on lost trials as the pass rate's does. Its values, and every other verdict, stand |
| `test_writer_promotion.py`, `test_writer_batched_launches.py`, `test_writer_acceptance_dry.py` | the looks `WriterEval` files are the ones read; the campaign declares only readings its arms land |
| `test_campaign_scorecard.py` | 18 comparisons for 17: one arm's cost that no test could read counts |
| `test_multiple_comparisons.py` | a declared comparison no test could read counts, so two families are larger than they were. A question asked after the runs reads the same family, and its sentence says the 5% does not cover that choice. The fixture declares the pass only where something grades one |
| `test_primary_readings.py` | the leads' own sentence on the level each one's interval is read to hold |
| `test_report_docs_accepted.py` | the id of the moved r5 input. The kit's page and schema were rebuilt to match |
| `test_what_each_test_decides.py` | walks `campaign_readings.py` too for a floor, a margin or a guardrail read on luck |
| `test_frontier_boundary_pillar.py`, `test_shown_rule_delivers.py` | only gained tests |
| `test_shown_rule.py` | seven comparisons the type checker could not follow, split. They were committed failing the type check, which had not been told of the new file |
| `test_held_out_cases.py`, `fixtures/shape_move` and the other pins | ids and digests of the files moved above |

`test_a_call_stands.py` is new. Its reads were written first and failed on the reviewed build for the reasons the reviews gave.

## The second reviews' round

Both reviews verified the first round and left six points. The four decisions on them stand under "The rule". What building them settled:

- `Counting.came` times each row's arrival: the later of its version's and its aspect's. A version came when it was named or when the first of its launches began, and a run put in after it had ended, when it was put in.
- The campaign's stated limit is worked out once, where its rows are called together, and held on each aspect's evidence (`versions_counted.called_at_most`), so the scorecard and every aspect's sentence print one figure.
- Where an arrival has no recorded time the page uses the "not shown" sentence, with its own reason: the existing one says that not every look was counted, which is not what is missing here.
- With no plan the leads' table says nothing of looks: each lead is read at a plain 95% for the look it is on.
- Every frozen row's reason is now held against its own figures (`test_held_out_cases.py`), not only the four that were wrong.

Tests: `test_a_call_stands.py`, `test_primary_readings.py`, `test_report_writer_promotion_pairwise.py` and `test_held_out_cases.py` gained tests, each written first and red. `test_held_out_cases.py` holds two moved ids. `test_what_each_test_decides.py` names
`bundle/assemble.py`, which asks the rule how often a campaign could call anything by luck. No other expectation moved.

## Chunk 03, as built

- The check of the control against itself goes through the same function as the campaign's rows (`_read_together` in `bundle/comparisons.py`), at the part of the 5% this read of its aspect may spend. It separates on nothing past the plan, or while a run of the arm has
  trials to come.
- `FamilyComparison.within_margin` marks a comparison called worse that its margin's own test also shows inside. The bundle's verdict stays "regressed", so the page can say both; the typed verdict a gate reads is "equivalent", with `shown_worse`.
- `Looks.past_plan` is the one place that says a plan is spent. The gate and the promotion both read it.
- `docs/serving.md` prints how often strong evidence fails identical versions for two and three candidates again, at the raised bar: 200,000 builds at each of four pass rates, the same script giving the old figures at the old bar.

- A quick comparison follows the same ruling, its advice with it ("The review round on Chunks 05 and 06"). As first built it did not.
- The two set-ups' own runs hold the check back too: while either has trials to come, nothing separates.

Tests changed: `test_aa_check.py` and `test_simulated_aa_check.py` are held to `campaign_verdicts`, the rule restated, in place of `family_verdicts` (the first decision above; owner ruling, 2026-12-24). `test_unknown_passes.py` names what decides, which the check now
asks. `test_typed_verdicts.py` only gained tests.

## Chunk 04, as built

- **The luck of a deciding row is its call's figure.** `comparison_luck.py` hands every page the corrected figure, how many comparisons it was read among and the interval the call was made on. So the word, the number, the range and the verdict have one source, and
  `test_one_figure_behind_the_words.py` holds them, and the gate's token, to it over every fixture page.
- **A lead has a number and no word**, in every table. A page still folds it where it folded it before.
- **What "shown" promises is worked out once** (`promise.py`), held on the frozen input, and printed once a page.
- **A row on which no case came out differently** was read, and says "No call" (`AspectReading.alike`). A row that waits for a run, came late, is spent or is held back keeps its own reason: the mark is set where the row is read, not worked out from a change of 0 and a luck of 1.

Decisions, each open to the owner's veto:

- `[DECISION: the promise reads "A gap is shown when its luck is 5% or less…", shorter than the sentence planned | half the pages say "clearly worse" and never use the word "shown", so "Shown means" explained a word the reader had not met; the cases and tries stand beside it already | user can veto]`
- `[DECISION: between 1% and 5% a row reads "likely better" by its luck and "shown better" by its call | the approved bands stay, and the line beside them says where "shown" starts | user can veto]`
- `[DECISION: with several versions compared, "how sure" leaves the cases to the table's head | each version's line repeated them | user can veto]`
- `[DECISION: a cost on which every case moved alike, on a measure with no declared range, is a lead with no word | no test here can read such a gap, so nothing calls it; it used to say "clearly better" beside "No call" | user can veto]`
- `[DECISION: on a campaign's deciding comparisons a head gives the interval's own level, "99.69% interval (adjusted for 16 comparisons)" | this departs from the owner's earlier rule that a head states the joint level, "95%" (design.md, number rule 4). That was true when every interval stood at one corrected level. The calls are now made one after another, and the intervals hold no level together, so "95%" there would be false. A quick comparison keeps the old head | user can veto]`

A page of several aspects says both rates in its first sentence, and a version named late says it is not judged and why: both decided in the reviews' round on Chunks 03 and 04, below.

**Expectations moved, each by the ruling of 2026-12-24.** The figure printed is the call's, so on a campaign the numbers and words below are read over all its deciding rows:

| Tests | What moved |
|---|---|
| `test_campaign_answer_blocks.py`, `test_campaign_first_screen.py`, `test_campaign_scorecard.py`, `test_campaign_warnings.py`, `test_code_page_luck.py`, `test_pass_checks_pages.py`, `test_presentation_one_reading.py`, `test_presentation_quiet_look.py`, `test_report.py` | a row's luck, its word and its likely range are the call's; "differed on only 1 case, too few to tell" where that is why |
| `test_doc_first_screen.py`, `test_page_one.py`, `test_aspect_tests.py`, `test_what_was_tested.py` | page one says how many comparisons a figure was read among, and carries the promise. Their old words and ranges are still held, on a quick comparison |
| `test_looks.py`, `test_report_forms.py`, `test_scorecard_baseline.py`, `test_number_policy_every_table.py`, `test_number_policy_written_page.py`, `test_chart_levels_once.py`, `test_presentation_axes.py`, `test_presentation_change_charts.py`, `test_presentation_number_forms.py` | an interval says its own level and what that was adjusted for; one column where the likely range and the call's interval are now the same. The old head is still held, on a quick comparison |
| `test_descriptive_contrasts.py`, `test_multiple_comparisons.py` | a lead, and a gap no test can read, give no word |
| `test_no_control_comparisons.py` | a choice is decided on every pair, so its cases go from 12 to 20 for the same gap to be shown |
| `test_floors.py` | **on the list that must not change.** Only where its warning's line stands under the verdict: the promise is one line more between them. No assertion on a floor moved |
| `test_hostneutral_sweepables.py`, `host_vocabulary_register.py` | a row for bundle shape 67, and one for each new module, all owed since Chunk 02 |
| `test_luck_withheld.py`, `test_what_each_test_decides.py`, `test_report_layer_direction.py`, `test_report_markdown_escapes.py`, `test_report_docs_accepted.py`, `reading_state_vocabularies.py` | names of new modules, fields and frozen inputs |

## The reviews' round on Chunks 03 and 04

A statistics review found six points in the guards (S1 to S6). A review of the pages and the gate found twenty (P01 to P20). One fix round takes them all. What a reader is promised does not change: at most 1 campaign in 20.

**The guards**

- `[DECISION: the check of the control against itself is read at the looks the calls are read at, late versions left out | a late version run twice moved the check to a second look of a plan of one, which left it nothing to spend, so it stayed quiet while the calls beside it stood | user can veto]` (S1)
- `[DECISION: with no plan, "shown inside the margin" on a score, a cost or a time is read at 5% x the look's share, as a call is | read at a plain 5% every time, a drop of exactly the margin was shown inside it at some look in 7.5% of campaigns over five looks and 13.5% over eight; under a plan it held | user can veto]` (S2) A quick comparison's advice stands.
- `[DECISION: the pass rate's margin is read at 1 - 5% x read_share(planned, taken), as a call and a scored margin are | user can veto]` (G1) This plan first let it stand, on a figure of 0.6% that came from sorted cases. The test bets on the cases in their order. With the
  cases in any order, 20 a look, each run once, no plan, and a version that truly loses exactly 20 points and gains nothing, a plain 95% each time showed it inside at some look in 1.5% of campaigns after one, 8.0% after five and 11.2% after eight. At the look's share it is 0.6% after eight, and 1.5% under a
  plan of eight. Under a plan nothing moved.
  What the two cost a version that really is as good. The score is 0 to 1, both means at 0.9, the margin 0.25; the pass rate is one try a case, both passing 9 in 10, the margin 25 points (3,000 campaigns a cell):

  | Read at | One planned look | First look, no plan | Second | Fifth |
  |---|---|---|---|---|
  | Level | 5% | 2.5% | 0.83% | 0.17% |
  | Score: cases for 80% shown inside | 48 | 54 | 66 | 86 |
  | Score: shown inside at 60 cases | 93% | 85% | 68% | 36% |
  | Score: shown inside at 100 cases | 100% | 100% | 99% | 91% |
  | Pass rate: cases for 80% shown inside | 44 | 50 | 62 | 80 |
  | Pass rate: shown inside at 60 cases | 93% | 88% | 78% | 60% |
  | Pass rate: shown inside at 100 cases | 100% | 100% | 98% | 93% |

  On the score, read after every 20 cases, 27% are shown inside at the second look where a plain 5% each time showed 71%, and 91% at the fifth.
- `[DECISION: the check's promise is said for what it holds | where one reading decides one aspect, a gap that would be called between two arms is never one the check stays quiet on; over several readings or aspects it can be (G2). Each time it is read, it raises an alarm by luck at most 1 time in 20 for each arm set up again. Read more than once it raises more over a campaign: with nothing differing, 3.3% of campaigns on one aspect at 20 cases, 5.8% over three aspects run one after another | user can veto]` (S3)
- `[DECISION: a deleted run that held results is a look, and its departure keeps when the first was scored | a deletion used to erase the look it made. The time is known when the run is deleted, so it is kept, which is stricter than counting the look at an unknown time. A run that held none records that it was empty and is no look | user can veto]` (S4) A departure recorded by an earlier build holds neither fact, so its
  count of looks stays a lower bound, and the gate now says so with the fewest there can have been.
- An aspect that runs later and brings more deciding readings than were foreseen for it can take the rate a little past 5%. First left as a stated limit (S5); counted again for Chunk 08 it passes 5% from the first reading too many, so the page now states the higher rate ("A later aspect that brings more").
- A choice with no control carries the promise too, with the higher limit where it passes 5% (S6).

**The margin and the gate**

- `[DECISION: every deciding pass-rate comparison that the margin's own test shows inside is typed "equivalent", shown worse or not | typed so only where a drop was also shown, a 5-point drop inside a 10-point margin read undecided and an 8-point one passed. within_margin stays the mark that a drop inside its margin was also shown worse | user can veto]` (P01) One place marks it (`bundle/assemble.py`), and the first sentence, the scorecard, both tables, "How
  sure" and the gate read that mark. Over growing drops the gate passes, then fails, and never goes from undecided to passed.
- `[DECISION: an accepted drop still passes where its margin was set after the results or it breaks a floor, and the gate's line says so | the owner's principle is to disclose rather than force a rerun | user can veto]` (P07) The coordinator is telling the owner, who may decide otherwise.
- The gate names the aspect where it read more than one (P13).

**The pages**

- `[DECISION: a version nothing can be claimed of reads "not judged" and why, in a few words, in the first sentence, the scorecard and the aspect heads; its rate and gap still show, and the longer reason stays under the table | "unclear" said the data could not tell, when the data was never asked | user can veto]` "Not judged yet: a run has not finished", and not "still running", which is untrue of a run that stopped and
  can be taken up again.
- `[DECISION: on several aspects the first sentence gives both rates with each change | a change is never said without the control beside it | user can veto]`
- `[DECISION: one table holds every reason a figure is withheld, in a short and a long form, and the long form names the version where others on its aspect are read | user can veto]` (P04, P18) `report/luck_words.py` `LUCK_WITHHELD`.
- `[DECISION: the glossary's likely range "leaves out zero exactly where the gap is shown (luck of 5% or less)" | the old rule, 10%, holds on a quick comparison alone; both figures come from the constants the calls use | user can veto]` (P05)
- `[DECISION: where a read's share is under 1, what luck is ends "counting every time it may be read" | with no plan the figure is raised for each read, and the line that defines it did not say so | user can veto]` (P06)
- `[DECISION: the "All aspects" cell is marked a lead, and a lead prints one range | user can veto]` (P09, P10)
- The full results count every tested comparison before any is folded away, and a choice's deciding pairs stand first, without the leads' lines (P02, P03).
- The words of P15 are as the review gave them, except the sentences that use clear, likely or shown. Those wait for the owner's answer.

- Found on the way: "How sure" gave the gap's luck after "no worse than the margin", where it read as doubt of the margin. It now gives none there; the table under it holds the figure.

**Limits found**

- A page frozen before this rule holds figures that were never raised for a second look. Its written page's line on what luck is still says they count every look, as a new one's do; the code page of the same evidence does not.

- A version named by no arm stops counting once every run of it is deleted, though its look counts. A sweep names none of its versions, and neither does a run put in by hand under no arm (G3). A run archived instead still counts. `docs/open-problems.md` states it; naming a
  sweep's arms at its launch is its own piece of work.

**Tests that changed or came**

New, each written first and red on the reviewed build: `test_aa_check.py` (S1), `test_typed_verdicts.py` (S2, P01, P07, P13), `test_a_call_stands.py` and `test_curation_seam.py` (S4), and in `test_one_figure_behind_the_words.py` S6, P02 to P05, P10 and P19. That file's one test (P11) now
reads, for every deciding pass rate of its campaigns, the word, page one with how sure it is, the full results, the matrix and its fold, the first sentence, the aspect's page, the row, the typed verdict and the gate, and holds all of them to one state; and the same of every pair of a choice.
Of the stored campaigns it reads the written page and the row on s1 (twice), s4, kairo, the scaled hot path and the seven of the first consumer's. Every other stored one names no control, or holds its pass rate as a lead alone (V08).

| Test | What moved, and on what ground |
|---|---|
| `test_campaign_first_screen.py`, `test_code_page_luck.py`, `test_floors.py`, `test_looks.py`, `test_page_one.py` | the line on what luck is counts the looks (P06), and the full results' line on what the calls decide (P02) |
| `test_campaign_scorecard.py` | "luck 50% or more" for "luck often" and "luck almost always" (P15) |
| `test_an_arm_that_answered_nothing.py`, `test_campaign_aggregate.py` | "a lead" in the row across every aspect (P09) |
| `test_campaign_warnings.py`, `test_code_page_luck.py` | a comparison inside the margin is typed `equivalent` (P01). No verdict of better or worse moved |
| `test_presentation_one_reading.py` | "The gap itself could be luck", with its figure, for the line on the stricter test (P15) |
| `test_multiple_comparisons.py` | "no worse than the margin", the one wording of every comparison a campaign is decided on that is shown inside its margin |
| `test_number_policy_written_page.py`, `test_doc_first_screen.py`, `test_report_docs_accepted.py` | the frozen page's two pass rates are inside its margin and now say so, as its scorecard did (P12) |
| `test_doc_first_screen.py`, `test_page_one.py`, `test_report_doc_facts.py` | a test that plants a luck and reads its words reads it against no margin (`read_against_no_margin`), since a comparison inside one says the margin's. Their expected words stand |
| `test_appendix_layout.py` | a lead's second range is gone (P10) |
| `test_luck_withheld.py`, `test_luck_on_written_blocks.py`, `test_page_one.py` | the one table of reasons, which names the version (P04, P18) |
| `test_report_forms.py` | over several aspects the first sentence issues two rates with each change |
| `test_one_figure_behind_the_words.py` | a level row nothing is claimed of reads "not judged" and why, for "unclear" |
| `test_what_each_test_decides.py` | names two modules that read the edge of "likely" to say it in words |
| `test_luck_words.py` | new cases for what a drop inside its margin says; no old case moved (V09) |
| `test_typed_verdicts.py` | one line of the gate's says "margin 40 pts" for "margin ±40 pts": the margin is one-sided (V09) |
| `fixtures/hot_path_oracle`, `fixtures/looks_pages`, `fixtures/writer_cases/held_out` | pages and frozen inputs, by the rows above. No bundle's bytes moved in the first |

The shared helpers this branch changed in Chunks 03 and 04, which the lists above left out (P16):

| Helper | Change |
|---|---|
| `campaign_moment_support.py` | reads a campaign at each stage, with a plan, a late version, a run left unfinished, a margin |
| `report_doc_support.py` | `make_quick` turns a frozen input into a quick comparison's, so the words the owner approved are still held where they still apply |
| `simulation_support.py` | restates the campaign's rule (`campaign_verdicts`) for the check of the control against itself |
| `style_support.py` | knows the promise and the luck line, which every page prints, so a lint of the writer's prose skips them |
| `fixtures/report_inputs/migrate_bundle_shape_67.py` | moves the frozen files; it now types a comparison inside its margin as the product does |

## The round on what verifying those guards and pages left

Verifying the statistics left three points (G1 to G3, above). Verifying the pages left eleven (V01 to V11).

- G1 is one rule for every campaign. A quick comparison's row, advice and gate read its bet, which already pays for every read ("Where the margin's looks met the bet"). The interval drawn against a margin is at the level the claim is read at, so no page
  draws one inside beside a claim that says it is not.
- What a launch could detect names the stricter test's gap beside the campaign's own, at the level a margin is read at on a first look with none planned, as its line says.
- `[DECISION: a rerun against a margin is sized for the campaign's next look | sized at this look's level, a rerun of the printed size would be read more strictly than it was sized for | user can veto]` Under a plan the size is as it was. A new campaign is sized at its one look.
- `[DECISION: the first sentence says "there is no verdict" only where no version of the aspect is judged | one version's unfinished run denied the verdict that the scorecard under it and the gate gave | user can veto]` (V01) Otherwise each version has its own sentence, "not judged yet" for the
  one that waits. The aspect's own page and the listing follow the same rule. A choice is judged where two of its versions have finished. A run that holds no result yet has no version in the evidence to name, so one line under the lead gives its id.
- Past the last look planned, a comparison carries no margin mark and its row is unread, by the same rule that prices the look (V02). A drop shown past the margin still warns.
- The gate's line on a late margin or a broken floor stands on every pass inside the margin, called worse or not (V05).
- `[DECISION: a comparison the question is decided on whose every case changed by the same amount, on a measure that declares no range, is "not judged", with that reason, in the one table of reasons | it is not a lead, and no test here can read it. Its row shows no luck figure any more: the one it showed was from a test
  that does not call such a gap | user can veto]` (V06) The reason's own row in the calls still names the cure, to declare a range.
- "No interval drawn, none computed" names the versions it is of, with the reason from the one table, where another version has one (V03). The written page's caveat on a margin names its versions (V04). It gives no reason beside them: a version nothing is claimed of has no interval against the margin, so the
  caveat is never of one.
- A lead's fold gives no second range (V07). V10 and V11 are words.
- `[DECISION: a declared floor with no plan stays at 95% at every look | as told; a broken floor warns and never decides | user can veto]` So a floor may hold where the margin's row on the same points is unclear, never the other way round. The written report names it in its caveat on looks, with a rate. Code's own page says only that a floor
  reads its own interval, uncorrected, so `docs/open-problems.md` states it.

New tests, each red on the build it was found in unless it says otherwise: `test_looks.py` (G1, 200 campaigns of unsorted cases over five looks, with the floor at the same points as its control), `test_typed_verdicts.py` (G1 on the reviewer's own campaign, V05), `test_one_figure_behind_the_words.py` (V01, V02, V03, V04, V06, V07, and the stored
campaigns of V08), `test_luck_withheld.py` (V06). G2, G3, V09, V10 and V11 are words only.

| Test | What moved, and on what ground |
|---|---|
| `test_looks.py` | with no plan a margin alone is a claim that paid for its look (G1), so the tests of a claim that did not pay now hold a declared floor; their expected words stand. A look's level reads 97.5% and 99.17% for 95%. An unplanned row counts more cases than one under a plan of three |
| `test_campaign_readings.py`, `test_campaign_readings_rollups.py`, `test_code_page_luck.py`, `test_campaign_scorecard.py` | where a test holds the row and the floor to one figure, its campaign now plans one look, under which they are one (G1). No expected figure of theirs moved, but one sentence's level in the last: 97.5% for 95%, on a margin of 30 points for 20 |
| `test_caveat_list.py`, `test_analyst_settle_reach.py`, `test_rerun_sizes_deliver.py` | sizes and reach against a margin are at the level the look, or the next one, is read at (G1). The first still holds four reruns of five, now through a second look |
| `test_luck_withheld.py`, `test_multiple_comparisons.py` | a constant change of cost, or of a score with no range, is not judged, for "a lead" or a luck (V06). Two tests of a luck that is stated now read a cost that varies by case |
| `test_one_figure_behind_the_words.py` | the stored half reads the first consumer's seven campaigns too (V08): frozen before a campaign's comparisons were called together, a drop inside the margin was typed undecided beside its row, which it now allows on those alone |
| `fixtures/looks_pages` | the lead's second range is gone from the fold (V07) |
| `test_block_levels_and_labels.py`, `test_chart_levels_once.py`, `test_report_projected_sample.py`, `test_rerun_size.py`, `test_report_doc_facts.py` | an interval against a margin, at a first look with none planned, is at 97.5% for 95% and so a little wider (G1) |
| `test_invoices_rung.py`, with the ladder's page | the cases that would show low effort inside its 5 points are 178 and 293 for 125 and 206 (G1) |
| `test_doc_first_screen.py` | the test a margin is read by would find a gap from 36 points up for 31 (G1). The sentence says "a margin" for "a margin or a floor", since with no plan a floor is read at 95% and finds a smaller one |
| `test_campaign_warnings.py`, `test_presentation_one_reading.py` | each holds a rule other than the level, so its campaign now plans one look and its expected words and sizes stand (G1) |
| `test_report_forms.py`, `test_presentation_number_forms.py` | a lead's range is read in its own row, the one place it prints (V07). For a rate that is the row's likely range, -3.1 to +6.5 points, for the stricter test's -3.9 to +8.2 the fold held |
| `test_declared_names.py`, the goldens of `test_hot_path_oracle.py`, three held-out writer cases | compared leaf by leaf with the build before: the margin's level, its interval, and the sizes and reason read from it (G1), one constant change not judged (V06), and on a page the lead's second range alone (V07). No evidence fingerprint moved |

## What building Chunks 05 and 06 settled

### The quick bet

`[DECISION: seven sizes, 1/4 to 16 | the plan's five stall on cases run once: a 24-point drop is found in 76% at 200 cases against 98%, a 15-point drop in 23% against 56% | cost at 20 cases of 6 runs: 77.2% to 73.4% for one candidate, 61.6% to 56.5% for three | user can veto]`

It is the coordinating session's decision, not an owner ruling. Every figure below is a share of simulated campaigns read after every case, at a bar of 20 times the candidates. A square bracket is a 95% range.

**What the two small sizes buy, on cases run once** (one candidate, the control at 60%):

| | Five sizes, 1 to 16 | Seven, 1/4 to 16 |
|---|---|---|
| 24-point drop found by 200 cases | 76.0% | 97.9% |
| 15-point drop | 23.0% | 56.0% |
| 10-point drop | 10.3% | 24.2% |
| Width of the interval at 200 cases | 46 points | 31 points |

**What they cost, on 20 cases of 6 runs** (a 24-point drop found):

| | Five sizes | Seven |
|---|---|---|
| One candidate, from 60% | 77.2% | 73.4% |
| One candidate, from 90% | 91.8% | 89.7% |
| Three candidates, from 60% | 61.6% | 56.5% |
| Three candidates, from 90% | 82.2% | 78.4% |

**It held.** The seven-size bet, counted on its own before any product code:

| Check | Bound | Counted |
|---|---|---|
| Identical versions, 5%, 50% and 95%, one and three candidates, to 100 cases (20,000 a cell) | 5% | 6 runs 1.7 to 2.7%, 3 runs 1.7 to 2.7%, 1 run 2.1 to 3.7%; the highest 3.67% [3.41, 3.93] |
| The same from 50%, one candidate, read on to 1,000 cases (6,000) | 5% | 3 runs 3.6%, 1 run 4.45% [3.96, 5.00] |
| 24-point drop from 60%, 20 cases of 6 (20,000) | at least 65% | 73.3% [72.6, 73.9] |
| A decision whose interval, at that moment, reaches zero | none | 0 of 58,238 |
| The true gap left out of the 95% interval by 20 cases, one shift alike on every case | 5% | 1.9% at 15 points; 1.8% for a 24-point drop in the rate |

- **Three candidates** find the 24-point drop from 60% in 56.4% [55.7, 57.0]. It is recorded and held to no floor.
- **The floors at 3 runs and 1** in the table of new tests were set from this count, about three standard errors of the test's own size under it. They were not set before it.

**Today's bet, with no lean, is ahead of it in places.** One last count settled which bet to ship, its rule written before it ran. A is the seven sizes, B is today's bet with no lean, C is the plain average of their evidence. Found by 20, 40, 60 and
100 cases, one candidate, 4,000 campaigns a cell on common draws, in %:

| Runs a case, control, drop | A | B | C |
|---|---|---|---|
| 3, 60%, 10 | 6.0 12.0 19.1 35.5 | 0.5 10.3 25.4 49.6 | 3.8 11.3 22.4 43.6 |
| 3, 60%, 15 | 12.7 30.2 49.7 80.2 | 1.7 31.2 61.3 89.1 | 8.8 30.8 56.3 86.0 |
| 3, 60%, 24 | 39.4 78.2 94.7 99.9 | 17.1 82.0 97.5 100 | 33.6 80.5 96.6 100 |
| 3, 90%, 10 | 12.6 25.5 40.8 67.9 | 0.1 10.0 35.1 75.6 | 7.9 21.1 39.6 72.2 |
| 3, 90%, 15 | 25.5 55.2 77.8 96.5 | 1.1 39.5 77.7 98.2 | 19.6 50.8 78.2 97.5 |
| 3, 90%, 24 | 56.8 92.9 99.3 100 | 14.4 91.6 99.8 100 | 49.1 92.7 99.6 100 |
| 1, 60%, 10 | 5.6 7.1 8.2 11.8 | 3.9 7.8 10.5 15.4 | 3.3 5.9 8.6 13.1 |
| 1, 60%, 15 | 8.0 11.5 15.8 27.2 | 6.2 14.3 20.6 33.5 | 5.3 11.2 18.1 30.0 |
| 1, 60%, 24 | 16.7 29.5 43.9 72.8 | 15.1 37.8 52.9 78.7 | 13.1 31.9 50.1 76.0 |
| 1, 90%, 10 | 4.9 11.0 14.1 22.1 | 1.7 9.8 17.0 28.2 | 1.7 8.1 13.2 24.8 |
| 1, 90%, 15 | 10.4 20.2 28.0 46.5 | 5.2 21.6 34.5 55.0 | 5.1 18.4 30.0 52.3 |
| 1, 90%, 24 | 26.2 43.7 63.4 88.9 | 19.3 52.1 73.1 92.6 | 18.5 45.5 68.3 91.4 |
| 6, 60%, 10 | 12.0 26.8 44.8 73.1 | 0.0 10.0 38.6 81.4 | 8.2 22.4 43.0 78.1 |
| 6, 60%, 15 | 28.1 63.8 86.6 99.2 | 0.6 44.1 85.7 99.7 | 20.9 59.0 86.4 99.6 |
| 6, 60%, 24 | 72.8 98.7 100 100 | 14.9 96.7 100 100 | 64.8 98.4 100 100 |
| 6, 90%, 10 | 25.2 55.0 76.8 96.3 | 0.0 7.6 47.3 94.7 | 17.9 47.1 72.3 95.9 |
| 6, 90%, 15 | 52.4 88.8 98.2 100 | 0.1 51.5 94.9 100 | 42.4 84.9 97.6 100 |
| 6, 90%, 24 | 89.5 100 100 100 | 12.6 99.2 100 100 | 85.0 99.9 100 100 |

- **The rule:** ship C if it leads A by 5 points or more somewhere at 3 runs, never trails A by more than 5 points anywhere, and its own counts hold. Otherwise keep A, and change the bet no more.
- **A stays.** C leads it by up to 8.1 points at 3 runs, and trails it by more than 5 in 10 cells, by 10.0 at worst (6 runs, 90%, a 15-point drop, 20 cases). C also finds the drop with a floor in 64.8%, under the 65%. Its false decisions held, 3.02% [2.70, 3.37] at most.
  Its interval was not counted, since the rule had failed.
- **Where B is ahead of A by 5 points or more,** 14 cells in all. At 3 runs, on a moderate drop read late: by up to 14.1 points (60%, a 10-point drop, 100 cases) and 11.6 (60%, a 15-point drop, 60 cases). At 1 run, from 40 cases on: up to 9.7 (90%, a
  24-point drop, 60 cases). At 6 runs, a 10-point drop from 60% at 100 cases: 8.3.
- **A small difference on cases run once takes many cases:** about a thousand at 5 points, about three thousand at 3. No surface may say that adding cases will show any difference.

**The interval** is the running one of the review round below, at 95% for one candidate and 1 - 5%/candidates for several. As first built it was this bet's alone, at the latest read, and left the true gap out too often: 16% to 22% where one version
passes nearly everything.

**What reads it, and what does not**

- Every yes/no reading of a quick question over the same cases. `FamilyComparison.basis` reads `direction`. With several candidates each needs the bar times the candidates, so the family's `correction` reads `bonferroni`.
- A score, and an arm with too different numbers of trials on some cases, are read by today's bet at their own level, and the page says so.
- "No worse than the margin" is read by today's bet, at the level it had. The line names that test and the most it allows, since its figure is not the interval's. The advice on such a question follows that test ("The review round on Chunks 05 and 06").
- **A trial nobody read counts against both sides** after every case, so a lead that turns on it waits.
- **A question asked after the results** is read as any other, since the bet leans no way, and the page says it was asked late.
- `[DECISION: the evidence word on a direction row is scaled by the candidates (3 and 10 times as many) | unscaled, a switch among five could read "needs evidence of 15 and this is strong (13)" | user can veto]`

**Trials the setup lost**

`[DECISION: quick rows wait on lost trials by the campaign's rule | counting each lost trial against both sides keeps 5% even then, but finds a 24-point drop in 41% instead of 74% at 5% lost | user can veto]`

It is the coordinating session's decision, not an owner ruling.

- **The rule is the campaign's own code** (now `shown.lost_trials`): a yes/no row waits where its lost trials could close the gap between the two rates. It is called nothing, draws no interval and is not advised as a switch (`held_back` reads `lost`), whichever bet reads it.
  What a margin reads on it stood whatever was lost; "A question with a margin" below says where it waits now.
- **A row waits only where it has something to hold:** a call, or evidence at the first step a switch is advised at.
- **The line says how to settle it:** run it again under a new name. A comparison continued never plays a recorded trial again, a lost one included. A trial cut by a cancel, an account that refused or a model that was not served does run again, so it is not counted as lost.
- **Trials nobody read are no lost ones.** The rule now says no where nothing was lost, as its text always did. A campaign's row that only unread trials hold back gives that reason.
- **The page already counted them:** the scoreboard's Lost column for each version beside the control, the print's "excluded" lines, and a note where one cause took more than 10% of a version's trials. Nothing was added.

Counted with the shipped bet, 4,000 comparisons a cell. A true drop from 60% to 36%, trials lost at random on both versions, share called worse:

| Trials lost | 6 runs, 20 cases: as shipped | Against both sides | 1 run, 100 cases: as shipped | Against both sides |
|---|---|---|---|---|
| 1% | 77% | 72% | 73% | 67% |
| 3% | 76% | 58% | 71% | 55% |
| 5% | 74% | 41% | 69% | 39% |
| 10% | 70% | 13% | 61% | 13% |

**Both paths hold a second kind of loss since:** one version losing clearly more trials than the other ("The review round on Chunks 05 and 06", with the table counted again).

**Readings where lower is better.** The first build took the wrong end for an unread trial there. Each such reading now reads as its mirror does: the same answers graded on whether they broke and on whether they held give one verdict, one advice and one evidence, with both intervals turned round, for a drop,
unread trials on either side, a margin and lost trials (`test_a_reading_where_lower_is_better_reads_as_its_mirror_does`). No measure the package ships is a yes/no one where lower is better, so these are a host's own. A rerun's size depends on how big the gap is, never on its sign.

**Tests changed, each citing the ruling:** `test_small_n_read.py`, `test_advice.py`, `test_rereadable_bet.py`, `test_quick_margins.py`, `test_onramp_reading.py`, `test_invoices_rung.py`, `test_presentation_one_reading.py`,
`test_typed_verdicts.py`, `test_what_each_test_decides.py`, `test_stats_guards.py`, `null_newcomers.py`, `advice_nulls.py`, `reading_state_vocabularies.py`, and `test_case_count_table.py` with its guide's table, `building-an-inventory.md`.
The table is drawn on the bet a yes/no question is read by. For two versions that fail on unrelated cases, run once, it asks for more cases than before (a true 90% against 80%: 375 to prove for 320), which is B's lead above.
The first commit missed the files that quote a quick line. They moved after it, for the same ruling: `test_campaign_warnings.py`, `test_one_form_per_measure.py`, `test_quick_bool_grader_is_a_check.py`, `test_quick_comparison.py`,
`test_quick_eval_files.py`, `test_quick_factorial.py` and `test_quick_guardrails.py` (when a row is decided, at what evidence, and its interval), and the lines `ladder.md`, `reading-reports.md` and `README.md` quote from the examples.
`test_report_svg.py` keeps its assertion and its number of cases, one of them now a case both versions get right.
A first screen says what is there, never what is not, so an unread trial that holds a quick row back is said as "went unread on it", in words of its own (`style.quick_waits_on_said`). `test_unread_readings.py` and `test_invoices_rung.py` pin those words where the reading is a yes/no one.
The test of an arm with too different numbers of trials keeps every assertion on a gap its lost trials cannot close, since one they can now waits.
`test_direction_bet.py` and `test_quick_yes_no_reads.py` are new.
`test_quick_results.py::test_a_question_with_no_margin_reads_the_pass_rate_against_zero_and_files_no_margin[undecided]` fails until Chunk 04 is merged: the scorecard says "unclear" for "No call" on a row that has no interval.

### The rerun size

`[DECISION: 1.1 x the paired t test's size, not 1.1 x the normal test's | the normal size called today's gap in 15% to 86% of reruns, 71% on average, where 80% was asked | user can veto]`

It is the builder's decision, not an owner ruling. The sign-flip judges a gap against how far the cases stray from zero, the gap itself among it. A t test does the same and a normal test does not, so on a large gap the normal size is far short.

**Counted** over 90 settings: 18 pairs of rates at 6, 3 and 1 runs a case, each at five levels from 5% to 5%/60, with 1,500 reruns each (500 past 120 cases), read by the exact sign-flip. Share of reruns that call the true gap, with 80% asked:

| Size | Lowest and highest | Mean | In 75 to 85% |
|---|---|---|---|
| 1.1 x the normal test's | 15% to 86% | 71% | 50 of 90 |
| The paired t test's | 0% to 85% | 70% | 49 of 90 |
| **1.1 x the paired t test's**, and never fewer than could call it | 62% to 93% | 81% | 74 of 90 |
| The same, the 70 settings of 20 cases or more | 74% to 93% | 82% | 61 of 70 |
| The same, the 20 settings of fewer | 62% to 86% | 78% | 13 of 20 |

- **Where it is outside 75 to 85%.** Under 20 cases the cases' gaps move in steps: 60% to 10% at 3 runs is called in 62 to 74% at 7 to 13 cases, and 95% to 45% at 6 runs in 70 to 73% at 10 to 12. From 100% to 80% at one run it is up to 93%.
- **What the keys print, by the campaign's own rule:** 80 to 84% in the five designs `test_rerun_sizes_deliver.py` holds, spent plans among them. The strict test's sizes, printed before, were called in 90 to 99%, on up to twice the cases.
- **A next look keeps today's cases,** so if today's gap is the truth it is called more often than a run all afresh: 81 to 90% in four of those designs, given 20 cases today at exactly that gap (800 each).
- The even-chance size (`cases_needed`) is called in 45 to 55% of reruns there.

**Which read is sized**

- `separation.rerun_read` owns it: the campaign's next look at its share, or, where that share is nothing, a new campaign's one look. The rows are the campaign's deciding rows; in a choice, every pair of arms on every aspect.
- The key's `basis` says which. A confirmation on fresh cases (a pick, or a question asked late) is sized as a new campaign's one look.
- **Two candidates beside a control** have no row between them, so their size stays at 95%, counted as arms that ran different cases.
- **Arms that share too few cases to pair** are read by the bounded test, which keeps its size, at the same look's level.
- **An undecided claim share** in the contrasts table keeps the bounded test, now at the next look's level over every deciding row, and its sentence names the look. A lead gets no estimate, since it decides nothing.
- **A caveat's step that adds cases** states no size where the plan is spent, since no added case would be read at anything.

**The smallest gap a run could show** (`detectable_gap`) is now this look's own, over every deciding row. It was a plain paired test at 95%, and with nine rows a gap of the size it named was called in 40% of runs. `detectable_gap_strict` stays: it is the test a margin or a floor is read by.

**The launch pre-flight**

- Its lead line says about how many points would be called better or worse 4 times in 5, at a first look where no number of looks is declared, on the pass rate of each new version alone. Anything else a campaign is decided on makes the gap larger, and the line says so.
- A yes/no check's own line is planned on the sign-flip (`DetectableEffect.yes_no`), so it loses the note that its bounded interval needs more cases. A share of claims keeps that note.

**Quick rows.** No surface prints a rerun size for a quick yes/no row. The one estimate a quick page gives is for an undecided claim share, which today's bet reads, and where the cases it would plan do not settle it, it says "more than N cases".

**Tests changed, each by the plan's "The rerun size":** `test_rerun_size.py` (a paired row's size, level and gap; the lead line; a rerun against no change is levelled by its look), `test_rerun_sizes_deliver.py` (one gap), `test_analyst_settle_pass_rate.py` (the row's level
and size), the pinned texts of `test_analyst_report_check.py`, and the `planning` goldens of `test_hot_path_oracle.py`. Every size against a margin, a floor or a bar stands as it was.

### Four tests the branch had missed

The whole evals suite had not been run on the quick branch, so the merge found these. One was a page over its budget, one a sentence over its rule, and two were expectations a decision here moves.

| Test | Cause | What was done |
|---|---|---|
| `test_report_style.py` (glossary) | the "evidence" entry had become two sentences. Behind it, "advice promise" had become 33 words, over the 28 a sentence may have | both said again in one short sentence |
| `test_analyst_contract.py` (help pages) | the `settle.passed` line took the "separation" page to 12,021 characters of 12,000 | the line says the same in fewer words. The budget stands. `test_analyst_report_check.py` holds the served text's new digest |
| `test_onramp_continuation.py` (a continuation's power) | right, by "The quick bet". The first run there already held 18.3 of the 20 a call needs, so 8 more apps with no effect call it in 52% of runs, and with the effect in 80%. On its seed that is 3 of 6 for both, which no longer tells the two apart | a first run holding 5.7. The count is 6 of 6 with the effect and 0 of 6 without. Reading the new apps alone gives 3, swapped shares 0, and a scale ignored 6 for both |
| `test_held_out_cases.py` (frozen cases) | right, by "The rerun size". One step of one case, `hot-path-scaled`, asked for 4,151 cases by the strict test, and asks for 3,262 by the one that will judge it (a 2.5-point gap, three rows, a new campaign's one look) | exported again with the script. No other file moved, and every row's reason still agrees with its figures |

### The review round on Chunks 05 and 06

Two reviews, one of the statistics and one of the tests and wording, came back on 2026-12-25: five points blocking. Everything below is built. Each decision is the coordinating session's unless it says the builder's; none is an owner ruling. Every
share is of simulated comparisons read after every case, and a square bracket is a 95% range.

**The interval**

- `[DECISION: a quick row's interval holds every gap that no read so far has ruled out | the latest read's could hold zero beside a standing call | user can veto]` It leaves zero out exactly where the version was ever called, so no row says "better" beside a range that holds none.
- `[DECISION: a gap is ruled out at a read only where this bet and the one before it both rule it out | this bet's own interval takes one shift, alike on every case, and missed the true gap in 14% to 22% of comparisons near 100% | user can veto]` The one
  exception is the builder's: where this bet leaves zero out and the earlier one does not yet, this bet's end stands. Taking the wider of the two latest intervals, as first asked, missed 19% to 67% where the true gap is 80 points or more.
- `[DECISION, the builder's: an interval is drawn where every case moved by the same amount | with the earlier bet beside it, it no longer misses there | user can veto]`

Misses of the true gap at some read, 8,000 comparisons a cell in the first seven rows and 5,000 in the rest:

| True rates, runs a case, cases | Called | True gap missed at some read | The cases disagree |
|---|---|---|---|
| 60% and 36%, 1, 100 | 67.8% | 2.0% [1.7, 2.3] | 0.7% |
| 60% and 36%, 3, 100 | 99.7% | 2.5% [2.2, 2.8] | 1.5% [1.2, 1.7] |
| 60% and 36%, 6, 100 | 100% | 1.0% | 0.6% |
| 60% and 36%, 6, 20 | 68.7% | 0.7% [0.6, 0.9] | 0.2% |
| 50% both, 1, 100 | 3.6% | 3.6% | 1.0% |
| 50% both, 6, 100 | 3.0% | 3.0% | 1.1% |
| 60% and 36%, cases spread by 25 points, 6, 20 | 77.2% | 0.5% | 0.1% |
| 90% and 80%, 1, 100 | 22.0% | 1.6% | 0.2% |
| 95% and 85%, 1, 100 | 35.3% | 1.7% [1.4, 2.1] | 0.3% |
| 95% and 90%, 1, 100 | 11.8% | 1.5% | 0.1% |
| 98% and 93%, 1, 100 | 20.4% | 0.8% | 0.0% |
| 100% and 97%, 1, 100 | 8.5% | 0% | 0% |
| 100% and 90%, 1, 100 | 94.2% | 1.2% | 0.1% |
| 100% and 76%, 1, 100 | 100% | 1.7% | 0.5% |
| 100% and 50%, 1, 60 | 100% | 1.3% | 0.2% |
| 99% and 2%, 1, 100 | 100% | 0% | 0% |
| One case in ten falls from 95% to 0, 6, 100 | 53.9% | 1.3% | 0.1% |

The interval as first built missed 5.1% on the first row, 14.3% at 90% and 80%, 16.2% at 95% and 85%, and 21.8% at 95% and 90%.

**When the cases disagree**

- `[DECISION: where the change over all the cases lies outside the interval, or no gap is left in it, the row is called neither way, advises keeping the control and draws nothing | withholding a call adds no false one | user can veto]` Both sides reaching the bar
  never happened in any cell above. The price is the last column.
- It is the third kind of row a rerun cannot be sized for. `[DECISION, the builder's: such a row says "run it again as a new comparison", since adding cases cannot undo a gap already ruled out | user can veto]`

**One luck and one range**

- `[DECISION: a quick row's luck is 1 over the strongest evidence it has reached for the side its change now points to, times the candidates, at most 100%, called or not | it is a true ceiling however often the comparison is read, it is what the running interval and the advice already stand on, and it keeps "clearly" alive | user can veto]`
  It is 5% or less exactly where the row is called. The side matters: by the strongest evidence for either side, a version that lost its first five cases and leads by one after eleven read "likely better (luck 9%)", on evidence that it is worse. That was so of 17 to
  20% of the rows alike versions read at 5 to 10%. A change of nothing points neither way and reads 100%. While the change keeps its side the figure only falls as cases are added. The evidence printed beside it is what the row holds now, so once that has faded the two differ. Its likely range is its interval. A row held for lost trials, or whose cases
  disagree, has neither, and says why. As first built the luck of a called row was the evidence it was called at, which left nearly every one at 2% to 5% and "clearly" out of reach.
- `[DECISION, the builder's: the corrected p a program reads on a deciding row is the same figure | two figures for one row is the clash this removes | user can veto]`
- **Left out: a score whose question leans,** every row of its comparison with it. That bet calls at a different bar from the one its 90% range leaves zero out at, so the two figures are not one, and it keeps the luck read once. A page that calls the other figures a
  ceiling names the aspect where they are not. An arm of a yes/no question whose trials are too uneven for the bet has no luck figure at all, as before: identical arms run that unevenly look different too often.
- `[DECISION, the builder's: a score with no lean, a late question among them, has its interval at 95% and not 90% | that is the bar it is called at | user can veto]`
- `[DECISION, the builder's: over several arms a score is called only where its own interval leaves zero out too | Holm alone could call a row whose range holds zero | user can veto]` In effect each arm needs the bar times the arms, as a yes/no row does.

What it costs a reader, 1,500 comparisons a cell. Luck is the middle one, with the middle half of them in brackets. "Before" is the luck of one read, which the page printed however often it had been read:

| Versions, runs a case | Cases | Luck before | Luck now | Its word moves | Reads "clearly", before and now |
|---|---|---|---|---|---|
| 60% and 36%, 6 | 10 | 3.1% [1.0, 9.4] | 13% [3.7, 42] | 53% | 25%, 5% |
| | 20 | 0.1% [0.0, 0.6] | 1.1% [0.2, 5.5] | 45% | 81%, 49% |
| | 40 | under 0.01% | under 0.01% [0.0, 0.1] | 5% | 99%, 94% |
| 60% and 36%, 1 | 10 | 50% [22, 100] | 62% [31, 100] | 3% | 0%, 0% |
| | 20 | 22% [6.5, 51] | 61% [18, 100] | 23% | 6%, 4% |
| | 40 | 4.9% [0.8, 19] | 18% [3.5, 62] | 48% | 27%, 12% |
| Alike at 60%, 6 | 10, 20, 40 | 64%, 60%, 55% | 100% each | 6%, 8%, 9% | under 1% |
| Alike at 60%, 1 | 10, 20, 40 | 100%, 73%, 65% | 100% each | 1%, 7%, 10% | under 1% |

On the drop at 20 cases of 6 runs, 30% go from clearly to likely and 14% to "no clear difference". Versions alike read "likely" or stronger in 3% to 7%, where one read gave 2% to 7%.

**A switch advised before the gap is called**

- `[DECISION: the switch is still advised at evidence of 3, and where the gap is not called the same sentence says so: "Advice: switch to v2, though the gap could still be luck." | the advice takes less evidence than a call, and beside "no clear difference (luck 33%)" it read as a second verdict | user can veto]` The words
  are the builder's: a page's first screen says what holds and never what does not, so "not shown yet" is out.
- `[DECISION, the builder's: on a question with a margin it says nothing of the gap | that advice rests on the margin, and its caveat says how far past it the version could be | user can veto]`

**The score left out, counted.** "Does v2 score higher?" needs evidence of 200 to call v2 worse, and its 90% range leaves zero out at 20. With v2 a fifth of the scale worse, a range that leaves zero out stood beside "proof pending" in 17% of comparisons at 20 cases and
65% at 40; a tenth worse, 0% and 23% (400 each, five-step scores). The other way, a tenth better, 3% at 40. One case: 12 cases, v2 at 0 on seven of them where v1 is at 1, reads "v2 behind v1, proof pending. The interval puts v2 between 8 and 81 points worse".

**Trials the setup lost**

- `[DECISION: a gap is also left open where one version lost clearly more trials than the other, a two-sided binomial on the two counts at 5% or less | counting only what could close the gap let a version that loses its own failing trials look better | user can veto]`
  This replaces "no new threshold". One function, `shown.lost_trials`, holds quick rows, campaign rows and pairs.
- `[DECISION: a row waits wherever it would be called or advised as a switch, on the evidence that call or advice stands on | the wait and the advice each had a bar of their own | user can veto]`
- **It counts trials, not cases.** One case whose six runs are all lost on one version alone holds its row (6 against 0, 3%), as do two cases run three times.

Two versions alike, one of which loses a share of the trials it fails: 4,000 quick comparisons and 1,500 campaigns a cell, on 20 cases of 6 runs, 40 of 3, 50 of 6 and 100 of 1, lowest and highest design. The quick bet is read after every case and counted if it is
called at **any** read, the wait judged at that read; the last read alone is beside it. The campaign is one row read once.

| Both pass | Failing trials lost | Quick, called at any read | Quick, at its last read | Campaign's sign-flip |
|---|---|---|---|---|
| 40% | 10%, 50%, all | 1.6 to 3.6%, 0.1 to 6.2%, 0 to 6.0% | 0 to 1.3%, 0%, 0% | 0 to 2.1%, 0%, 0% |
| 70% | 10% | 1.7 to 3.4% | 0.3 to 2.5% | 1.0 to 5.1% |
| | 30% | 2.6 to 6.0% | 0 to 0.7% | 0 to 1.5% |
| | 50% | **1.7 to 9.4%** | 0 to 0.1% | 0 to 0.1% |
| | 75%, all | **0.9 to 17%, 0.3 to 27%** | 0% | 0% |
| 80% | 30% | 3.4 to 5.7% | 0 to 2.4% | 0 to 4.6% |
| | 50% | **4.0 to 10%** | 0 to 0.6% | 0 to 1.1% |
| | 75%, all | **3.9 to 21%, 3.0 to 35%** | 0% | 0 to 0.1%, 0% |
| 90% | 30% | 2.0 to 4.7% | 0.7 to 4.0% | 1.8 to 6.9% |
| | 50% | **5.0 to 9.4%** | 0.1 to 5.9% | **0.1 to 9.7%** |
| | 75% | **8.5 to 21%** | 0 to 6.6% | **0 to 9.9%** |
| | all | **12 to 42%** | 0 to 5.3% | 0 to 5.5% |
| 95% | 50% | 1.6 to 6.8% | 1.6 to 6.5% | 6.4 to 7.7% |
| | 75% | **3.9 to 13%** | **1.2 to 12%** | **1.9 to 15%** |
| | all | **7.9 to 26%** | **0.1 to 20%** | **0.1 to 25%** |
| 98% | 75%, all | 0.1 to 5.7%, **0.1 to 12%** | 0.1 to 4.8%, 0.1 to 8.8% | **0.6 to 14%, 0.9 to 24%** |

**The limit left** is in bold, and leads its entry in `open-problems.md`. A few lost trials are neither clearly uneven nor enough to close a gap, and a quick comparison is read while they are few. The hold then withdraws most of those calls, which is no help to a reader
who stopped at one. The case that matters is every failing trial lost, since a grader that raises on an answer it cannot read does just that.
`[DECISION: the limit is written down, not closed | counting each lost trial against both sides keeps 5% and finds a 24-point drop in 41% instead of 74% at 5% lost | user can veto]`

**A question with a margin**

- `[DECISION: its advice follows the margin alone (but for a drop called worse, "Five small fixes"), and a drop shown worse and shown inside the margin fails no build on a quick comparison either | the owner's ruling of 2026-12-24 on campaigns, applied here | user can veto]` The print, the gate and the exit
  code follow it, and the page says both.
- `[DECISION, the builder's: an arm called better is advised as a switch whatever the margin's bet has reached | better is no worse | user can veto]`
- `[DECISION: a quick row its margin advises as a switch, or would show no worse, waits for the lost trials too: where they could take the version past the margin, or one version lost clearly more | a grader that raises on wrong answers hid a drop of 27 points behind "switch to v2" and a passing build | user can veto]`
  It keeps the control, is never `equivalent` or `within_margin`, and the advice says what is open: "The trials that were not graded leave open whether v2 is within the 10 points you allow." A lead those trials leave open is still not a lead, and the advice to switch on the
  margin then says what it rests on: "The trials that were not graded could not take v2 past the 10 points you allow.", never "switch to v2. v2 is ahead, but ... leave that open".
  Counted at a margin of 10 points, on cases run once: 98% against 72% with every failing trial lost, the switch falls from 60 of 60 to 0; 95% against 80% with half lost, from 58% to 5%. Two versions that both pass 90% and lose 3% at random on 60 cases are advised it in 68%, as before (68.5%).
- A drop called worse whose margin evidence stands between 3 and 20 advised the switch while the build failed. It keeps the control now ("Five small fixes").

**The rerun size, again**

- `[DECISION: two cases more under 20, on the four-in-five size | sizes under 20 were called in 68% of reruns on average, one more gives 81%, two 88% | user can veto]` Over 221 designs it is now 52% to 100%, 89% on average, and under 70% in 13, each a big gap on
  cases run once. The even-chance size gets no added cases: two more would call it in 73%. Under 30 cases it is not given at all now ("Five small fixes").
- `[DECISION: a row held for lost trials gets no size | adding cases that lose as many settles nothing | user can veto]`
- The launch estimate names the stricter test's reach only where it prints as the larger.

**A comparison read while a case is still to run.** The bet reads the cases in one order, up to the first some version has yet to run. The change and its counts were read over every case, so a row could say "39 points behind, better, between 13 and 100 ahead".
Every figure of the row is now over the cases the bet read, and it says how many wait.

**The 24-point drop from 60%, what this round costs it**

6,000 comparisons a cell (1,500 at 100 cases), each read by the bet alone and then with everything this round adds. The interval changes no call. With no trial lost, the rule for lost trials changes none either:

| Runs a case, cases, candidates | The bet alone | With this round | Withheld: the cases disagree |
|---|---|---|---|
| 6, 20, 1 | 73.7% [72.6, 74.8] | 73.6% [72.5, 74.7] | 7 of 6,000 |
| 6, 20, 3 | 56.3% [55.1, 57.6] | 56.3% [55.1, 57.6] | 0 |
| 3, 20, 1 | 37.8% [36.6, 39.0] | 37.5% [36.3, 38.7] | 18 of 6,000 |
| 1, 20, 1 | 17.7% [16.7, 18.7] | 17.7% [16.7, 18.7] | 0 |
| 1, 100, 1 | 73.0% [70.7, 75.2] | 72.5% [70.2, 74.7] | 8 of 1,500 |
| 6, 20, 1, and 5% of trials lost on both at random | 69.5% [68.3, 70.6] | 68.0% [66.8, 69.2] | 5, and 83 held for lost trials |

The 65% floor holds, and so does every other floor of `test_shown_rule_delivers.py`.

**Tests whose expectations moved,** each by the decision named:

- By the interval and the disagreeing cases: `test_stats_guards.py`, `null_newcomers.py` (which restates the product's rule), `test_small_n_read.py`, `test_advice.py`, `test_rereadable_bet.py`, `test_campaign_warnings.py`, `test_typed_verdicts.py`, `test_onramp_reading.py`,
  `test_one_form_per_measure.py`, `test_presentation_one_reading.py`, `test_invoices_rung.py`, `test_quick_eval_files.py`, and what `ladder.md` and `reading-reports.md` quote.
- By the margin's wait for lost trials: `test_quick_yes_no_reads.py`'s test of a margin on a lead that waits. Six trials lost against none are clearly more, so it now keeps the control; six against one are not, and the switch stands.
- By the strongest evidence as the luck: `test_typed_verdicts.py` (a row reads "clearly worse" again), the two first shards in `test_stats_guards.py` whose newcomers choose how many cases to add by the figure they read, and what `ladder.md` quotes (12%, where it was 13%).
- By the switch that says the gap could be luck: `test_advice.py`, `test_onramp_reading.py`, `test_invoices_rung.py`, `test_presentation_one_reading.py`, `test_quick_yes_no_reads.py`, and what the guides quote. README's line was also two rounds old, and says 4 points now.
- By one luck and one range: `test_presentation_first_screen.py` and `style_support.py` (the line that explains luck ends with the quick comparison's own sentence, which is held to the style rules), and `test_analyst_report_check.py`'s digest of the served text.
- By lost trials: `test_campaign_readings.py` (two cases lost whole on one side now hold the row, so the called half loses one) and `test_what_each_test_decides.py`.
- By the launch estimate and the glossary: the `scaled` and `scaled_two_aspects` goldens of `test_hot_path_oracle.py`, one line of each page and one sentence of the estimate. By the reason printed for a missing interval: `fixtures/looks_pages`.
- The first shard of the skewed newcomers fell from 25 to 6 of 200 read once: the cases disagree in most of the rest.

**For Chunk 07,** guides that still describe the bet before: `serving.md` (the gate's line on strong evidence, and its table of false failures, which holds for a score alone), `concepts.md` (Advice), `reading-reports.md` ("A small comparison on the quick path") and `ladder.md` (rung 3d's CI note).

**For Chunk 08,** the certificate's claims:

- **Retire or reword:** `small-n.once.skewed`, `small-n.continued.skewed.separates` and `small-n.continued.skewed.strong-better`. The versions there differ case by case and are alike only on average, which "better" does not cover. Restated now: 3.3% of 1,000
  read once, 13.7% of 600 continued, and strong evidence in 11.5%. Count them as a stated limit.
- **Recount:** `small-n.gate`, `small-n.interval`, `advice.decided-arms` (a score's arms are now called only where the interval agrees), and the binary and on-ramp newcomers, which hold restated (0.8% and 1.6% once, 3.5% and 2.3% continued).
- **Add:** the quick bet at most 5% ever, one to three candidates; its interval's misses, and how often the cases disagree, over the table above; what the rule for lost trials leaves; the rerun size with its two cases; the 24-point floors.

### Where the two rounds met

The round on Chunks 03 and 04 (753f28b51) is merged into this one. Both sides' decisions stand; none had to give way.

- **One reading of a quick question with a margin.** The two were two readings before: this round's advice, gate and exit code followed the margin's bet, while the typed verdict came from the older interval test and the page from the floor's reading. Now the margin's bet is asked once, and the
  verdict, the marks, the advice, the print, the gate, the exit code and the page all follow it. A row shown inside its margin is `equivalent`; a drop shown worse and inside stays `regressed` and is marked, as on a campaign. "No worse than the margin" is the wording of both.
- **The question's margin is a margin its row states**, so the page no longer says such a row has none.
- **A row held for lost trials is never `equivalent` or `within_margin`**, on a quick comparison or a campaign, whatever its margin's own test shows of the trials that were graded.
- **One table of reasons.** "The trials not graded leave it open" and "the cases disagree" are two rows of `LUCK_WITHHELD`, beside the campaign's own, and a quick comparison's scorecard gives its reason from there too.
- **What luck is** ends with the campaign's clause on how often it may be read, or with the quick comparison's sentence; no page has both.
- **The glossary's likely range** leaves out zero "where luck is 5% or less (10% on a quick comparison that counts one read)": a score that leans still draws the second.
- The schema, the generated references, the page goldens and the served text's digest were made again from the merged code.

Tests: `test_quick_yes_no_reads.py` holds the one reading in five states (every case alike, a drop inside, still open, wrong answers lost, as many lost on each side). `test_one_figure_behind_the_words.py` has two campaigns more, a row held for lost trials with and
without a margin. `test_campaign_readings.py`'s test that a floor and the row's margin agree leaves out a row held for lost trials, by the decision above: the floor reads the graded trials alone and may read held beside it. `test_quick_margins.py` and the page goldens say "no worse than the margin" for "equivalent, within the measure's margin".

### Where the margin's looks met the bet

The round on what verifying Chunks 03 and 04 left (3b568e1fd) is merged on top.

- `[DECISION: on a quick question with a margin every reader takes the bet's own reading: the word, within_margin, the typed outcome, the "could be as much as" figure and the advice | it already holds however often it is read, and one page must not give two | user can veto]` The merged code had two:
  the ladder's rung 3b printed that low effort could be 14 points behind, and its page's To settle row said 17.6, by a test that paid for its looks a second time. `floors.pass_bet` is the one place a quick comparison's pass rate is found, and `margin_held`, a page's row, its interval against the
  margin and the reason it is open all read it. A campaign's row stays on `margin_reading`.
- **It covers a pass rate the question is not asked of too.** Where a trial has no answer, the question's check leaves it unread and the pass rate counts it failed, so the two are different rates. The row reads the bet on its own. Its interval is then the bet's as well: the fold showed a second range beside it, from a
  test read as if once.
- **Its reason rounds as the interval beside it does,** to the nearest, and up only where the nearest would sit on the wrong side of the margin. A campaign's still rounds away from the claim.
- `[DECISION: the rerun size beside a quick margin stays the campaign's | the size for the bet needs its power counted over the shapes a case's change can take, in three places, two of which read a frozen input that does not say a bet read the row | user can veto]` **It is a size for the test a campaign's next look would
  read the margin by, so it is too large here.** Counted on rung 3b, 150 comparisons a size: the bet shows low effort inside its 5 points four times in five at about 105 invoices if the two are alike and 215 if they differ as this run saw, where the page says 178 and 293. At those the bet shows it in all and in 99%.
  At a 10-point margin on cases run once, about 300 and 500 for a printed 363 and 562.
- **"No interval drawn"** takes one form, naming the version and why: "No interval drawn for Pass rate on v9: added after the first results."
- What could be seen at launch prints the stricter test's gap at the margin's own level. With four versions the two gaps print alike from about 100 cases; with eight versions the stricter one is the smaller.

| Test | What moved, and on what ground |
|---|---|
| `test_one_figure_behind_the_words.py` | new: a quick question with a margin, met, not met, and asked of a check the pass rate parts from, gives one answer and one figure in its verdict, advice, gate, print and page. The sentence on an interval nobody computed takes the one form |
| `test_invoices_rung.py`, with the ladder's page | rung 3b's row reads 14 points for the 17.6 of the campaign's test; rung 3c's row has one range for two |
| `test_rerun_size.py` | the cases at which the stricter test's gap is the larger, the same, or the smaller: 100 cases of four versions and 100 of eight, for 48 and 100 of four |

### What the tests' verify left

The verify of the tests and wording (T1 to T6, and what was left of N1, N5, N6 and N7), and the coordinating session's addition on the version a call favours.

- `[DECISION: a call, or an advised switch, whose favoured version lost more trials than the other says so beside it; disclosed, not held | holding every such row would cost real calls wherever a few trials are lost at random | user can veto]` "4 of v2's 40 trials were not graded, and none of v1's.
  If they failed, v2 passes 90%, not 100%." It takes the place of the plain count of what was not graded, on the quick print, the campaign's page (a choice's pairs too) and each fold, and stands under a written report's table. It is silent where the favoured version lost as large a share or a
  smaller one, and where the two rates print alike. No call moves.
- `[DECISION, the builder's: a row whose cases disagree asks for a new comparison everywhere | no number of added cases settles it | user can veto]` The advice, the print's last line and the family's disclosure say so, and the disclosure stops inviting more cases. With several candidates it names how
  many need one and still invites cases for the rest. On a question with a margin, To settle reads "a new comparison" where it read 2,540 cases, and "re-run the lost trials" for a row held for those; the planned step and the `settle.margin.` figures refuse a size for both, as they already did with no margin.
- `[DECISION, the builder's: how a held row is settled is said one way, "run it again as a new comparison" | "under a new name" was wrong where the runs are kept in memory, and the page is written before anything knows where they are kept | user can veto]` `serving.md` says that a
  new name is what makes a new comparison of runs that are kept.
- The disclosure on a version whose trials are too uneven no longer promises that its row says its own bar and level.
- **Whole points** in the sentence on an interval too: "up to 47 points better" for "between 0.03 and 47", and the margin's own figure beside it.

| Test | What moved, and on what ground |
|---|---|
| `test_quick_yes_no_reads.py` | new: a disagreement on a question with a margin gets no size on the page, in the plan or from the settle figures; one version of three disagreeing leaves the others theirs to add; unread trials that could make the cases disagree hold a call; what a call says of the lost trials, in six states. Moved: the advice's words where the cases disagree, "as a new comparison" for "under a new name" (the page now says what the print does), and the disclosure's dropped clause |
| `test_shown_rule.py` | new: a loss is uneven by what each side ran, counted on both sides (5 to none, 6 to none, 9 of 100 against 9 of 300) |
| `test_rerun_sizes_deliver.py` | new: an even chance's size under twenty gets no added cases (gone since: "Five small fixes") |
| `test_page_one.py`, `test_one_figure_behind_the_words.py` | new: the same sentence under a written report's table, and on a campaign's change and a choice |
| `test_advice.py` | the advice's words where the cases disagree |
| `test_campaign_warnings.py` | an interval's sentence in whole points: "up to 47 points better" for "between 0.03 and 47", and "up to 48" for "between 0.1 and 48" |

### Five small fixes

- `[DECISION: advice, gate and exit code agree on it | a page that says "switch" while the build fails contradicts itself | user can veto]` On a question with a margin, a drop called worse and not shown inside the margin advises keeping the control, whatever the margin's evidence has reached. It
  amends "its advice follows the margin alone". 360 of 360 trials against 346 over 60 cases, with 7 to 10 points allowed, read "Advice: switch to v2" over an exit of 4.
- `[DECISION, the builder's: two arms apart get no even-chance size under 30 cases, and the refusal names the four-in-five size | no size there can be called an even chance, and pages print only the four-in-five one | user can veto]` Measured as the size a t test gives, 5% spread over 1 to 24 rows:

  | Size | Designs | Reruns that call the gap |
  |---|---|---|
  | under 20 cases, each run once | 698 | 2% to 74%, 25% on average |
  | 20 to 29 cases, each run once | 167 | 20% to 47%, 40% on average (20 cases for 100% against 80% call it in 20%) |
  | under 30 cases, each run 2, 3 or 6 times | 401 | 5% to 100%, 56% on average |
  | 30 to 70 cases, each run once | 226 | 29% to 52%, 46% on average; under 38% on 5, each a control that never fails |
  | 30 to 70 cases, each run 2, 3 or 6 times | 40 | 45% to 57%, 50% on average |

  An exact count would bring cases run once to 49% on average at any size. It says nothing of cases run several times, which the sizing is not told of, so it would leave the second row of trouble as it is.
- `[DECISION: a quick pass rate the question is not asked of is a lead, a number and no word | "clearly worse" stood beside "it is not called better or worse" | user can veto]` The mark is on the comparison, so the campaign's page and a written report say one thing. Its range stays the interval its bet leaves.
- "What is left uncalled may still be real: the luck figure above says how likely" loses its last clause: luck does not say how likely a gap is to be real. The sentence before it was not true of every quick page, since a reading with no range is read once. It now says what each asks for.
- `[DECISION, the builder's: a ceiling prints no figure from 95% up, where it would read "almost always" | up to 97% of the time rules out as little as up to 100% | user can veto]` The words stand alone, a luck column holds a dash, and a report writer's `luck` key is refused there. The band words are as they were.
- A quick comparison that asks no question said "clearly worse, a lead" of its pass rate, on a luck of one read. It says "a lead" since "One word for a gap that is called".

| Test | What moved, and on what ground |
|---|---|
| `test_quick_yes_no_reads.py` | new: a drop shown worse, 1 point short of being shown inside its margin, keeps the control and fails; a pass rate the question is not asked of is a lead, four ways; a ceiling that rules nothing out prints no figure, on a yes/no check and a score; beside two versions the lead's interval keeps the level of the others, and the line on what luck alone would give leaves leads out |
| `test_doc_first_screen.py`, `test_report_doc_facts.py` | new: the same ceiling on a written report's table, its "How sure" line and what the editor is told |
| `test_rerun_sizes_deliver.py` | `test_an_even_chance_s_size_under_twenty_cases_takes_no_more_of_them` is gone with the size it pinned (by the 30-case decision). New: none is given on five designs that would have had one, and five sizes that are given deliver 38% to 66%. The first of the five designs a rerun's size is counted on had an even-chance size under 30, so it is refused one (same decision) |
| `test_invoices_rung.py`, and two printed rows of `ladder.md` that `test_doc_blocks.py` replays | the pass rate over every check reads "a lead" where it read "no clear difference": the question is asked of the whole invoice |

### Four leftovers the guides' writer found

- A margin is said one way wherever the code describes it: the drop below the control you accept, and a version shown within it is no worse than the margin. "Before it is shown worse" stood in eight places, the five named and `analysis/aspects.py`, `analysis/campaigns.py` and
  `kernel/declaration.py`, and as an error in `quick/result.py`. Two of them also said that with no question asked a drop is never shown worse, which is gone too.
  The check on retired rules now reads `reference.md` and `surface.md` as well, which amends Chunk 07's decision to leave them out.
- `[DECISION, the builder's: in a campaign with no control, a pair of arms' pass rates is listed as "corrected", its reason says the campaign is decided on it, and one held back says nothing is claimed of it | the pair was called and tagged beside "a lead, never a finding" | user can veto]`
  `contrasts_list` gives such pairs first. The stored field `verdict` stays "untested", since no test against a control ran.
- Four comments and docstrings that described the old rule are corrected, and rung 3b of the ladder says its two sizes are on the safe side for a quick comparison.

| Test | What moved, and on what ground |
|---|---|
| `test_no_control_comparisons.py` | new: a deciding pair says so and is listed "corrected", its cost is a lead, and a pair held back claims nothing. The listing's standings gain "corrected" (the decision above) |
| `test_skill_retired_wording.py` | the scan reads the generated guides too |
| `test_analyst_report_check.py` | the digest of the served help: the sentence on a margin, diffed against the text served before |
| `test_held_out_cases.py`'s files `s2` and `toyhost` | built again: the reasons of their pairs, and nothing else, by the decision above |
| `test_appendix_layout.py` | one phrase of the line over the called table, which the five small fixes reworded and this file was not run for: the old line was untrue of a reading that declares no range |

### One word for a gap that is called

The owner's ruling of 2026-12-25 (`.prawduct/owner-rulings.md`): at a luck of 5% or less a gap the campaign is decided on reads "shown better" or "shown worse", over 5% to 10% "likely better, not shown", over 10% "no clear difference"; a lead gets none of these words;
and the head over a range of changes is "Likely range (adjusted for N comparisons)", its level stated once in the Methods.

- The word follows the call. Where the figure decides (a campaign's row, a quick row whose luck is a ceiling) a gap is shown at 5% or less. Where it does not (a report stored before, a quick score whose luck counts one read) the word follows what the comparison's own test called, whatever the figure says.
- When a gap is shown is said once a page: "A gap is shown when its luck is 5% or less, likely up to 10%, and could be chance above that." On a page where the figure decides nothing it is "A gap is shown where its test calls it; any other is likely up to a luck of 10%, and could be chance above that."
- `[DECISION, the builder's: colour follows the word, so only a gap that is shown is coloured or set strongly | a likely loss was in the warning colour, which reads as a finding | user can veto]`
- `[DECISION, the builder's: a verdict of tests that part is counted, "shown worse on 1 of 3 tests, no clear difference on 2", and with none shown says how they lean, "undecided. 1 of 3 tests leans worse but is not shown" | "partly shown" names no test | user can veto]`
- `[DECISION, the builder's: a gap with no luck figure that was called, a tool never called or a count, reads "shown" too | it is the same call, and "better" alone reads as a weaker word | user can veto]`
- `[DECISION, the builder's: "In its favour" and "Against it" list what is shown only | they listed a gap at 5% to 10% as a point for or against, which "not shown" contradicts | user can veto]`
- **A range that is not the likely range says what is read on it, and no level** ("Range the margin is read on (adjusted for 18 comparisons)"), since the ruling takes the level out of every head over a range of changes. On a stored report that holds a luck and no likely range it is "Interval it is called on"; where the arms were never paired, "Likely range (unpaired)". The Methods state each one's level once. A guardrail's note keeps its own 95%. A sentence under a margin says "the likely range puts" of the one and "the interval allows" of the other.
- **Heads that keep a percentage** are of what each version did by itself: its cost, its latency, its pass rate, a share of raters. So are the "Level" column of a table that compares two arms or two settings, where no luck is held, and an exact rate from a blind read.
- A margin's label and the chart's head ran together where both were long. The label now goes on a row of its own above the head, on one line, wherever less than a word's room is left between them, in the kit and in the pages drawn by code. The page check fails two labels of words closer than 6 px on one row.
- `[DECISION, the builder's: the caption says the margin's lines "differ from" the likely range since the margin "is read by a test of its own", not that they are wider because its test is stricter | on the billing chart one end is wider and the other narrower, and on Kairo's page both are narrower, since a margin's range is not adjusted for the campaign's other comparisons | user can veto]`
- `[DECISION, the builder's: on a quick comparison, a pass rate that comes out as the asked reading does on every trial is that one comparison, and takes its call and its word | the page said "shown better" at its top and "a lead" in its table, of the same 17 of 20 against 8 of 20 | user can veto]`
- `[DECISION, the builder's: a campaign the engine ran keeps that rule to a pass made of one check | reading it off how the trials fell would count one comparison fewer, or let the drop accepted on the pass rate stand for the reading's, by what came out | user can veto]`
- A pass rate that parts from the reading asked about stays a lead and says what decides: "a lead (luck 5%); the question is decided on Right score". It names up to two readings and counts more. The line on what the aspect shows says it once.
- `[DECISION, the builder's: on an aspect whose plan of looks was not kept, the Methods give the condition its ranges hold under and no level | a level stated beside "more looks were taken than planned" is one the ranges do not hold | user can veto]`
- Seen on the page: "likely range -12.9 to -1.8 pts" is wider than the mark over it and ran into the next column, so the column is now as wide as its caption.
- A note on unread trials stands beside a lead where they could move its luck across 10% or turn its direction. It stood at 1% too, where a word turned, and no word turns there now.
- The skill files changed only in the table that turns luck into words and in the tagged example a test compares with the code, so the skill has a new entry in `PROMOTIONS.toml`, not measured. The guides changed only in examples a test compares.
- Eight breaks of the code, one at a time, each turned named tests red: the word on the rounded figure, the figure deciding where another test does, a lead shown, a lead tagged by its luck, a head with no count, nothing likely, and each of two levels left out of the Methods. Thirteen more did the same for the pass rate that is the asked reading, the words that say what decides, the heads of the ranges that are no likely range, their levels, the caption and the room between two labels.
- **Left.** The statistics certificate's claims and `luck_nulls.py` still count how often luck alone gives 1% or less, which no page names any more. The figure is as true as it was.

Tests whose meaning moved, each by this ruling unless said otherwise:

| Test | What moved |
|---|---|
| `test_one_word_for_a_call.py` | new: the word on either side of 5% on the figure and not its rounding; a gap called by a test of its own; a lead at any luck; one shape in the first sentence; one explanation; one head, on every chart of changes and its table, a margin's too, on a report as it is stored now and as it was before; each version's own figures keep their 95%; the caption under a margin |
| `test_one_figure_behind_the_words.py` | widened: a pass rate that is the asked reading on every trial has its call and its word, and one that parts from it, on a second check or on one run the check never read, is a lead that says what decides |
| `test_presentation_chart_clearance.py` | new: a margin's label and the head stand apart at six widths, with the margin to the left, in the middle and to the right |
| `test_luck_on_written_blocks.py` | new: a chart and a table of changes head their ranges alike |
| `test_chart_levels_once.py` | s1's written report: its five charts of changes are headed by name, and only its two charts of each version's own figures state a level |
| `test_presentation_axes.py`, `test_presentation_change_charts.py` | a chart of changes says its level nowhere on the picture, where it said it once in the head; the data still holds it |
| `test_quick_yes_no_reads.py` | new: the same on a quick page and print; two versions' head and the level in the Methods. A pass rate is a lead beside its reading only where the two part on some trial, so the fixture of two checks now has cases they part on; with nothing asked, a pass rate that is one reading takes its call. `test_a_difference_on_every_case_prints_the_luck_of_all_of_them` takes that name, since the figure it holds no longer has a word of its own |
| `test_stats_guards.py` | the edge at 1% is gone, with the band it parted; the one at 10% is held, and 5% is the call's (`test_luck_words.py`) |
| `test_no_control_comparisons.py` | "best of several candidates" is not said once an arm is shown worse, at 5%, where it took "clearly", at 1% |
| `test_looks.py` | a level is read in the Methods, where it was in a head or a cell. One test of a page whose families differ is two halves: the family that kept its plan has its level stated, the other its condition |
| `test_doc_first_screen.py` | a planted luck of 5% or less is planted as called, since the word follows the call. "How sure" counts what is shown and says how the rest lean; what a cost gap adds is said "not shown" from over 5%, where it was from over 10%; the key to the marks names the range and prints no level |
| `test_page_one.py` | 5% reads "shown worse", where it read "likely worse"; a row at 5.01% joins it, "likely worse, not shown" |
| `test_campaign_scorecard.py` | a choice's pairs have their level, 98.8%, in the Methods, once, where the page left it out (renamed for it); a pass rate on an aspect asked nothing, which the campaign is decided on, reads "shown worse", where its cell added ", a lead" and the page's first line did not (renamed for it) |
| `test_block_levels_and_labels.py` | what `block_render` says of a chart of readings' intervals is what they are, where it was their level; the chart's data still holds the level |
| `test_number_policy_written_page.py` | a campaign's ranges have their level, 99.69%, in the method line and nowhere else, where each head printed it (renamed for it); the same of the interval a stored report's changes are called on, and of a margin's |
| `test_number_policy_every_table.py` | two arms compared head their interval with what it is, where the head gave its level, and the Methods state that once (renamed for it) |
| `test_report_doc_facts.py` | one comparison's stored verdict is planted to agree with its luck, since the word follows the verdict there |
| `test_appendix_layout.py` | "In its favour" and "Against it" list what is shown, and what is not is folded, where only what could be chance was; the line on what luck alone would give counts a luck of 5% or less, where it counted "likely or better" and "clear" |
| `test_luck_on_written_blocks.py` | a gap not shown carries no warning colour; a drop inside its margin and not shown reads "no worse than the margin", where the word for its luck stood first |
| `test_campaign_warnings.py` | the pass rate of a quick campaign whose question is asked of another reading leads its line as "a lead", where it said "likely better"; with no question asked, a pass rate that is one reading is "shown better" as the reading is |
| `test_luck_words.py` | the band takes whether the gap was called; the edge at 1% is gone and one at 5% is held; a figure stands beside a tag and no longer takes its place |

Tests whose words moved and nothing else: `test_block_render_formatting`, `test_code_page_luck`, `test_analyst_skill`, `test_advice`, `test_analyst_report_check` (two digests of the served help, diffed: the line on the tag form, and in the editor's
the line on the contrast's keys), `test_campaign_answer_blocks`, `test_campaign_first_screen`, `test_campaign_page`, `test_campaign_provenance`, `test_doc_page`, `test_invoices_rung`, `test_measure_names_on_the_page`, `test_multiple_comparisons`, `test_one_figure_behind_the_words`, `test_one_form_per_measure`, `test_pass_checks_pages`, `test_presentation_one_reading`, `test_presentation_quiet_look`,
`test_quick_answer`, `test_quick_bool_grader_is_a_check`, `test_quick_claims`, `test_quick_comparison`, `test_quick_eval_files`, `test_quick_factorial`, `test_quick_guardrails`, `test_quick_results`, `test_report`, `test_report_forms`, `test_report_presentation`, `test_report_vocabulary`, `test_scorecard_baseline`, `test_small_n_read`, `test_typed_verdicts`, `test_unread_readings`. Goldens: `looks_pages/planned.md` and `unplanned.md`,
and five of `hot_path_oracle/`, read line by line against the pages before: words, heads and levels moved, first sentences say "on at least one of N comparisons" beside every luck that counts several, and five notes on unread trials are gone, which stood only for the edge at 1%.

### One wording for one comparison

Reading the eight pages of the section above found six faults of wording. Printed words only: no gate token, verdict name, stored field or exit code moves.

- **A quick comparison still open is said one way everywhere**: the print, the page's first line, both scorecard tables, the head of the fold, the table of comparisons, and page one of a written report. The bands are the owner's (2026-12-25): over 10% "v3 ahead of v1, but that could be chance", in a cell "ahead, could be chance"; over 5% to 10% "v3 likely better than v1, not shown". "; proof pending" follows where a question is asked and its bet can still call it.
- `[DECISION, the builder's: past 10% a quick row keeps the way it runs, where a campaign's says "no clear difference" | the page's own advice, one line up, says "v2 is ahead" and may say to switch, and the next cases may yet call it; a campaign is read once and its gap has no more to come | user can veto]`
- `[DECISION, the builder's: two versions that read alike have "no clear difference" on the first line too, and too few cases say so | "level with v1" and "ahead" stood there beside those words in the row | user can veto]`
- `[DECISION, the builder's: with no question asked, the first line says the same with no "proof pending", where it said "undecided" | nothing was asked, so no proof is waited for, and "undecided" stood beside "likely better, not shown" | user can veto]`
- Where the first line leads on no reading, which was where the only check is one of the world's state ("A question asked of a check of the world's state" mends that) and is where a design lists no grader, it names the closest to shown, as a campaign's does. It said that the evidence leaves the versions undecided, beside a row that said how it leans.
- **What still says "undecided" or "proof pending" alone** is a row no luck speaks for: its lost trials could turn it round, or its cases disagree. So does a secondary reading beside a question, which its own row calls "a lead".
- **Left.** On a written report over a quick comparison, a question about a score reads "no clear difference" past 10%: the stored row does not say that a bet reads it, and a field for it is more than words.
- No bracket holds another. In a scorecard's cell the figure follows its word after a comma. A cost that is shown and accepted is "v2 costs 33% more than v1: shown, and within the margin", then its luck in the one bracket.
- "How sure" over several versions opens each line on what it is of, as the table's head does, with no other colon: "Candidate 1214: **cost shown higher**; **quality no worse than the margin.**", or "Option alpha: …" where no control was named.
- What no test holds is said of none of them: "No clear difference in either test", "in any of 3 tests".
- **The line on what luck would make of a list** is "If nothing differed, we would expect fewer than 1 of these 18 to reach a luck of 5% or less. 3 did." It is checked over every count: "fewer than 1" is said under 20 comparisons, where 10 had read "about 1". From 20 up it is "at most about 2 of these 30", since a luck reaches 5% at most that often. Over a single comparison it says nothing: "fewer than 1 of these 1" tells no more than its own luck.
- The head of a fold that opens on code's own words opens on a capital, and its clauses are parted by semicolons where one holds a comma.

| Test | What moved |
|---|---|
| `test_quick_yes_no_reads.py` | new: an open comparison said one way on the print and all over the page, ahead, behind, with no figure, likely and over five cases, with a question and with none; two that read alike; a score; a check of the world's state. A row pinned as "behind v1, proof pending" has the word of its luck |
| `test_appendix_layout.py` | new: the line on what luck would make of a list, over eight counts. "about 5 of these 100" is "at most about 5", "In fact 10 have one" is "10 did" |
| `test_doc_first_screen.py` | new: what no test holds, in either and in any of three; a quick row's way in "How sure"; what each of several arms is, with a control and with none. A quick row that no figure is held for says "ahead, could be chance", where it said "no clear difference" |
| `test_one_word_for_a_call.py` | new: a cost shown and accepted has one bracket |
| `test_advice.py`, `test_campaign_warnings.py` | two versions that read alike have "no clear difference", where the first line said that the evidence leaves them undecided |
| `test_presentation_one_reading.py` | the question's row is read whole, where it was cut at the first semicolon |
| `test_report_doc_facts.py` | the editor is told a quick row's way, as the row says it, and still no figure where it holds none |

Tests whose words moved and nothing else: `test_campaign_scorecard`, `test_invoices_rung`, `test_luck_words`, `test_one_figure_behind_the_words`, `test_onramp_reading`, `test_quick_factorial`, `test_quick_judged_compare`, `test_quick_margins`, `test_small_n_read`, `test_typed_verdicts`. Goldens: both of `looks_pages/`.

**Found, and no wording:** a quick question over an eval whose first check is an expression on the world's state is never decided. The next section mends it.

### A question asked of a check of the world's state

A quick question over an eval whose first check is an expression such as `state.lit == "yes"` was never decided: 17 of 20 against 8 of 20 was called nothing, with no advice and no word on why, and a drop never failed the gate. It was so at 2692dcd39 too.

**Why.** A design lists such a check by its text, as its template does (`AspectDesign.measure_order`). The evidence reads the check's rate under the name the engine mints for it, `goal_state:` and the text (`goal_check_measure`). Four places compared the one with the other: the reading a question is decided on, the reading the advice is about, the reading a page or print leads on, and `Result.grader_readings`.

**What was built.** One function turns what a design lists into the names its evidence has (`listed_readings`, `analysis/bundle/trials.py`), and all four read the list through it. It looks up whether the evidence holds that check; it does not try one name and then the other.

- `[DECISION, the builder's: the design goes on holding the text, and the name is made where the list is read into the evidence | the declaration gate admits a check by its text alone, every stored design holds it, and a quick comparison is continued by its design's digest: filing the minted name would leave every stored comparison undecided, and would call an unchanged eval changed and run its cases again. No stored field moves | user can veto]`
- A stored comparison is decided when it is read again, and continued with only its new cases run. A store written before the change was read and continued to check it.
- `Result.contrasts`, `Result.verdicts` and `Result.gate(readings=)` take the check as the eval lists it as well as by its key. The first two returned an empty list, which reads as nothing tested.
- Both arms' figures on such a check are said as counts ("Lit check was met on 8 for v1 and 17 for v2"), as every other check's are, where they were said as means.
- The same split on an engine campaign whose design lists a check in `measure_order`: its page led on the pass rate, over a question decided on that check, and now leads on the check. `primary_readings`, `pass_checks`, floors and bars already read a check by its text rightly.

| Test | What moved |
|---|---|
| `test_quick_state_check.py` | new: 17 of 20 against 8 of 20 called and advised on the print and the page; a check against a function reading the same trials, over eight questions, alone and beside a guardrail; a check listed second; a program's names for it; a comparison stored, read again, continued and read against another control; an engine campaign's lead |
| `test_quick_yes_no_reads.py`, `test_a_check_of_the_world_still_open_is_said_one_way_too` | the print and the page lead on the check, where the print named it "the closest to shown" and the page led on the pass rate: those words stood in for a lead this fault had lost. The words themselves are still read, over evidence whose design lists no grader |

### Two columns headed "Called"

"By aspect, arm by arm" said "shown better" and the fold "Calls and statistics" said "Better" of the same gap, both under "Called". The fold on an aspect's page and the one in a written report's full results ("What is called better or worse") now take the words every verdict has. Printed words only: no stored field or gate token held "Better". "No call" and "Not tested" stand.

| Test | What moved |
|---|---|
| `test_one_word_for_a_call.py` | new: both columns read for one gap, better and worse, and for one that is not called |
| `test_appendix_layout.py`, `test_one_figure_behind_the_words.py`, `test_report.py`, `test_report_presentation.py`, `test_unread_readings.py`, both of `looks_pages/`, and `scaled.json` of `hot_path_oracle/` (one cell, six bytes, in each of its six bodies) | "Better" and "Worse" under "Called" are "Shown better" and "Shown worse" |
| `test_writer_case_minting.py` | the note it quotes was reworded with the guides (a33d41b86), so it quotes a sentence the note still holds |

### The last reading of the pages

A review drew the pages again and found 21 faults, and the guides' writer four more. What a page promises, what it calls a gap and what it advises now each come from one place.

- **Whether the promise holds is decided once** (`promise`, `analysis/promise.py`), over the tests the campaign is decided on, and page one, Methods and a report's input all read it. It was decided twice. A plan at its last look with a cost beside the pass rate lost the promise on page one, since a cost's looks were never measured, though a cost beside the pass rate is a lead. An aspect past its plan lost it in Methods alone.
- `[DECISION, the builder's: an aspect past its plan leaves the promise standing | it calls nothing, so it adds no chance of a wrong call | user can veto]`
- **A campaign that asks no question is decided by each aspect's pass rate** (owner, 2026-12-24), and every place that still said "every finding is a lead" now says so: Methods, the sentence stored with the evidence, the glossary.
- **An aspect or control chosen after the results is said with no question asked too**, and there the page does not promise 1 in 20: "How often luck alone would show a gap here is not known: what is compared was chosen after the results." A campaign that asks a question had the late line and still printed the promise under it, so it loses the promise as well; Kairo round 2 is one.
- `[DECISION, the builder's: with no question, an aspect or control with no recorded time says nothing new | an analysis stored before the time was kept must not be told its control was chosen late, nor in time | user can veto]`
- **Two versions compared with no control** are what such a campaign is decided on, so its first line, its folds and its tables say each pair as a change is said, with its luck. They said "alpha ahead of beta", "a lead" and "no separation" of one pair.
- **Word, luck and call follow from one count.** The word for evidence ("weak", "moderate", "strong") was graded by the candidates alone where the luck beside it counted every comparison tested together.
- `[DECISION, the builder's: a build fails on strong evidence that a candidate is worse exactly where the print calls it strong | the gate counted the candidates alone, so over a score nothing is asked of it would now fail a build on evidence of 13 that the print calls moderate, at a luck of 15%. Such a build passes, where it failed: the one exit code this round moves. With a question nothing changes | user can veto]`
- **A quick cost that moved by the same amount on every case** says "not judged (every case changed by the same amount)" and no luck figure: the t test has no spread to measure luck by, so the figure it printed was not one.
- **A spent plan is named in the first line, with what to do**: "not judged: this is read 3 of a plan of 2", then "Ask the question again in a new campaign." It said "not judged (read past the last look planned)" and nothing else.
- **The first line says how many cases would settle a gap that is likely and not shown**, with no margin declared too, since the rerun size already knew it.
- `[DECISION, the builder's: what to do about every row left open follows all the rows | a page of nine rows broke off after each for its own count of cases | user can veto]`
- **A margin has one worst case beside the advice**, the likely range's, and the margin's own test says its figure in Methods. A first line gives the margin its size: "shown worse, within the 15-point margin you accept", "no more than 15 points worse, the most you accept". Cells and the gate keep the owner's words.
- **What a figure of luck means is said over the page, where a figure stands**: a page whose only figures are inside a fold does not open on it.
- **A chart's head that is wider than its chart takes a second row**, on the page and in the still picture, and the kit's check fails a text that starts left of its chart. That check found more than heads: on a phone, labels of rows and of margins began up to 19 px left. A column of labels is now as wide as the reader's own typeface draws them, and a margin's label allows for figures of one width, which a browser measures too narrow.

| Test | What moved, and by which decision |
|---|---|
| `test_one_figure_behind_the_words.py`, `test_looks.py` | new: a cost beside the pass rate at the last look, and an aspect past its plan beside one inside it. A change read past its plan keeps the sentence on the 5%, where Methods said that it is not shown; a choice past its plan judges no pair and states no level |
| `test_campaign_freeze.py`, `test_code_page_luck.py`, `test_page_one.py`, `test_report_docs_accepted.py` | the aspect's own time is listed with no question asked; Kairo's page says that how often luck would show a gap is not known; the id of the input its report was written on moved with that |
| `test_evidence_fingerprint.py`, `test_host_surfaces_listing.py` | a sentence the evidence holds was reworded (no question asked, no control named): the stored one is put back before the old digest is taken, and the second file's pin is taken again. No figure moved |
| `test_guardrails.py` | what decides a campaign with no question, pinned whole |
| `test_campaign_answer_blocks.py`, `test_presentation_quiet_look.py`, `test_one_memo_per_decision.py` | a pair is said as a change is, with its luck; two versions that tie have "no clear difference" |
| `test_typed_verdicts.py` | evidence of 13 that v2 is worse is "strong" with one candidate and "moderate" with two, as the exit code already had it. New: a build fails on it exactly where the print says strong, with a question and with none, over one score and two |
| `test_presentation_one_reading.py`, `test_invoices_rung.py`, `test_advice.py` | the size of the margin in the first line, one worst case, the count of cases after the rows, and a secondary reading "the question is decided on Whole invoice score" |
| `test_campaign_warnings.py` | a tie's first line says what each passed and how far apart they could be |
| `test_one_word_for_a_call.py`, `test_presentation_first_screen.py`, `test_quick_yes_no_reads.py`, `style_support.py` | the line that explains luck names each band in words, "likely" and "not shown" among them, so what looks for those words reads around that one line |
| `test_presentation_chart_clearance.py` | new: a long head on two rows, and the check on a text left of its chart. The kit's five example pages were built again |
| `test_multiple_comparisons.py`, `test_campaign_create_declares.py`, `test_floors.py`, `test_campaign_scorecard.py` | why nothing is compared with a control, and where the versions are compared, which is said only where they are; the sentence on what decides an aspect nothing is asked of; pairs in the words of a change |

Goldens: those of `hot_path_oracle/`, and the held-out writer cases that hold a reworded sentence. The five pages and their evidence were drawn before and after and compared line by line: words moved, and no figure.

**Left.** A page of several versions on several aspects still opens on one paragraph of every reading (issue #1696).

**Three sentences after that.** `[DECISION, the coordinator's: three lines left in the engine's words are said plainly, and the tests that quoted them move with them | the words were wrong, not the facts | user can veto]`

- An aspect put to the question late is said to be chosen, by name: "The aspect billing and its margin were chosen after its results existed, so they were not fixed in advance.", or "Each aspect …". Where one aspect was chosen late and another holds only a late margin, the line says "Criteria on every aspect …", since the plainer sentence would be false of one of them. A line with no aspect in it is as it was.
- The fact a report's editor is given on a pair: "1017 is shown better than it on billing". A pair names an arm ahead only where its luck shows it, so a likely gap never comes here.
- Why no guardrail was checked: "No version is named the control, so no guardrail was checked, which is not the same as held.", or "The version named the control has no results here, so …".

Moved with them: `test_campaign_provenance.py`, `test_campaign_freeze.py`, `test_eval_contract.py`, `test_one_memo_per_decision.py`, `test_campaign_planned_arms.py` (its check that nothing late is said looks for words both forms share), `test_guardrails.py`, `test_report_doc_facts.py`. No golden, stored case or guide moved.

**Two sentences and a test's helper after the merge with the guides.** With no version named the control, a written report opened on "a rerun has to confirm any difference" beside a pair it shows better; it now says the versions are compared with each other, two at a time. A quick comparison with no question opened its Methods on a campaign's sentence, and now says that every reading decides it. A campaign with no question was thought not to use the looks its design plans: it does. The tests' helper dated its design after the results, and is mended.

### The closing list

What verifying the pages and the statistics left. Nobody reviews after it, so each item below was seen on a drawn page, before and after.

- **A margin's size under a spent plan is one for a new campaign.** The page said "about 72 cases in all", and a simulation showed the margin in 0 of 25 campaigns extended to that, since a look past the plan shows nothing. The size now says "in a new campaign that plans one look" and is counted for that one look; the note under To settle says it of the margin's counts, and a floor's count, which this campaign can still settle, stays "in all".
- `[DECISION, the coordinator's: a size for a new campaign says that it plans one look, and that it shows the gap four times in five | the count assumes both: 30 cases show the gap in 79% with that plan and in 66% with none | user can veto]`
- The margin's size is said in fewer words, "at most 10 points worse on tone … if it differs as here", so that it stays one sentence of 28 words.
- **Luck is explained wherever a figure of it or a word for it stands above the folds**, so on a comparison of numeric scores too, which printed "likely worse" and no line. An arm read in parts, one for each answering model, still has none, since only a fold lays its figures out.
- `[DECISION, the coordinator's: one count for the word, the gate and the advice | with no question the advice counted the candidates alone, so over two graders it advised a switch at evidence of 5.7, which the page calls weak. Its bar is now 3, or 10 for a switch hard to undo, for each comparison tested together, twice on a score with no question or one set after the results. An advice in time for its question never moves: over 472 readings of the tests' own comparisons every bar and advice was the same | user can veto]` A stored comparison keeps the bar it holds.
- **An aspect's own page promises no more than its campaign's page can.** Billing declared before the runs promised "at most 1 campaign in 20" on its own page where tone was chosen after its results. The aspect's page cannot see that, so it leaves the sentence off when its campaign has other aspects.
- **Beside a gain, a margin is said as what was shown:** "v2 is 40 points higher than production, and shown not to be worse by more than the 10 points you accept."
- **A chart's row counts the cases that differed and leaves "too few to tell" to the values table**, since the longer reason crossed the card's border at 688 px, and breaking it after "cases" would have made its second line the longer one.
- **The statistics fold's "Called" column** says a lead as the contrasts table does: "No call: a lead; the question is decided on Passed score".
- **Left:** the claim `shown.choice.7x1`, which holds at 1.7% with or without the correction and so guards little. Dropping it takes a count again. No claim reads the advice with no question over several graders, so no shard was counted again.

| Test | What moved, and by which decision |
|---|---|
| `test_one_figure_behind_the_words.py`, `test_presentation_one_reading.py`, `test_campaign_scorecard.py` | the size for a new campaign, in the first line and under To settle; four times in five in every size. New: a spent plan's margin beside its gap, a floor that is not sent to a new campaign with it, the size counted for one look, a margin beside a gain, an aspect's own page, and the luck line on four pages of numeric scores |
| `test_advice.py` | the glossary's words for the advice. New: with no question the word and the advice agree, on two checks and on a score, at both bars, asked late too |
| `test_quick_yes_no_reads.py` | a lead in the statistics fold. With two checks a switch takes 6, so the comparison that waits for its lost trials now holds five wins, where four reached the old bar; what it asserts is the same |
| `test_luck_on_written_blocks.py` | new: the note of a change that too few cases hold up |

## Chunk 07, as built

**The rule is explained once.** `measuring-soundly.md`, "When a gap is shown, and what that promises", says what "shown" means, why to ask few comparisons, what to name before the first run, when a call waits and what the promise does not cover.
Every other guide links there and says only what its own reader needs: `reading-reports.md` what each word and figure on a page means, `serving.md` what fails a build, `design.md` why. The quick path's section is rewritten around the one running score.

**`design.md`** gains a short section on what a page may call better or worse: the two choices it once rejected (the sign-flip, one family over every candidate) are now the chosen ones, each with why it was turned down and why that no longer decides it.

**The analyst and the editor** are told that on what the campaign is decided on the luck figure is the one its call is made by, that every other difference is a lead, and that a gate, floor or margin keeps its own stricter test. The rubric's seven lines are unchanged.
The ledger entry says it is not measured.

`[DECISION: a lead may stand on page one | where it bears on the call and passes the test the instructions already had: its luck times the comparisons read on that arm stays under 10%, or it leans one way on every aspect, three or more. It is cited by its numbers and called a lead. The call never rests on one, cost aside, since a cost gap luck cannot explain is often the whole reason to keep what runs today | user can veto]`

`[DECISION: the round-b note's headline says "1214 shows no clear gain in quality and costs 2.6 to 3.9 times as much", where the owner approved "quality is mixed" on 2026-12-23 | corrected over the campaign, none of its three pass rates is under 10% and what leaned each way is a lead, so "mixed" would teach the overclaim the editor sends back. It still gives both sides of the trade | user can veto]`

`[DECISION: the editor is not told to send back a page that lacks the sentence on what "shown" promises | code prints that sentence, and the editor may raise only what the analyst's document can change | user can veto]`

`[DECISION: open-problems.md gains one entry, "What more cases cannot rule out" | it held two of the four limits. A kind of case too rare to be in the set, and something else changing between the runs, were only in this plan's Risks | user can veto]`

**The check** is `test_skill_retired_wording.py`: twenty retired rules, five of them the words and heads the ruling of 2026-12-25 replaced, each by the words its sentence cannot do without (`retired_wording_support.RETIRED_RULES`), looked for in every guide, the report kit's and every skill file, over line ends. Each is held to find the sentence as it was once said.

`[DECISION: the check leaves out reference.md and surface.md | they repeat the code's own descriptions. Five of those still say a margin is how far a candidate may fall "before it is shown worse", which is false since a drop is read against zero, and are the code's to mend: actions/engine.py, harness/writer_eval.py, ops/analysis.py, quick/contract.py and quick/result.py | user can veto]`

**Tests changed, by the ruling of 2026-12-24:** two of `test_analyst_skill.py`, which held "per comparison and uncorrected", "not the engine's verdict" and a lead "kept off page one", and the round-b headline and tags.

**The owner's words of 2026-12-25, in the guides and the instructions.** The words for the bands and the heads were with the owner when this chunk was built. They are ruled, built ("One word for a gap that is called") and now said in the prose:

- Each guide says what to do with a word, beside what it means: act on "shown"; take "likely, not shown" as a reason to run more cases; read "no clear difference" as "this run cannot show one". `reading-reports.md`'s table of verdicts had one row for the last two and "not judged", and has three.
- `design.md` says why a range is headed by its name: `99.69%` is exact and nobody can use it, and "95%" is true of the calls together and of no one range.
- The analyst's table of luck says what each band can carry: the call, a call of low confidence, nothing. The exploratory headline no longer says "likely": it tells of refusals, not of the pass rate, so it is a lead.
- The editor is told what `clear_difference_unsaid` holds: leads that luck alone would give 1% of the time or less. The instructions called them "clear differences".
- `open-problems.md` prints 19% for lost trials at 30 cases, where the count was 18.75%.

`[DECISION: the analyst is asked to use page one's own words for how sure a gap is, and the editor may send back one like "clearly" as a should_fix | the ruling is on code's words, and a second word on the same page reads as a second strength. It never blocks a report | user can veto]`

`[DECISION: "clearly better" stays where a person's rating is meant ("people would rate the newer model's replies clearly better") | it is no gap a test calls | user can veto]`

**Read beside the pages, once each comparison was said one way.** Five quick pages (open, likely, shown, two alike, no question) and two campaign pages were drawn and the guides read against them. The guides now say what a quick comparison prints past 10%, "ahead, could be chance", and that more cases can settle it, where they said "undecided" or "no clear difference". Evidence and luck are tied by one line: with one candidate evidence of 10 is a luck of 10%, and 20 is 5%. `no difference is shown` goes on to "The closest to shown is", as the page does. The claim cited in "In a hurry" says "over 10% it could be chance", true of both kinds of page.

`[DECISION: the analyst's and the editor's instructions are left as they are | past 10% they have the analyst write "no clear difference" and rest nothing on it, which stays right of a quick row that also says which way it leans; an edit would be one more change nobody has measured | user can veto]`

**What the final page review found in the guides** (FP3, FP4, FP13, FP15, FP16):

- The guides and the exploratory story said that with no question every reading is a lead. A campaign with no question is decided on each aspect's pass rate (the ruling of 2026-12-24), and they now say so, with why a question is still better: only one can rest on cost, speed or one check, take a margin, or show what was chosen before the results. The check on retired rules holds it.
- A quick comparison follows another rule, and the guide says which: with no question every reading it has is decided, a cost too, all corrected together, and any of them can fail a gate.
- The evidence a quick comparison needs is 20 times the comparisons tested together, not times the candidates.
- The CHANGELOG entry opens with what a host does first, and went from about 3,700 words to 2,450. It drops "Not moved: the check of the control against itself keeps its own test", which contradicted the entry's own line on it and the code.

**The last pass over the guides,** on the pages as redrawn. What an aspect, a control or a rule for what passes costs when it is chosen after the results is now said in `reading-reports.md`, `measuring-soundly.md` and `design.md`: the page promises no rate, question or none, so name them before the first run. A choice's pairs, a margin's size in the first line, the advice on a margin and what a secondary reading is a lead beside are quoted as they print. `strong-evidence-worse` counts the comparisons tested together, in the guide, the CHANGELOG and `MIGRATIONS.toml`.

## Chunk 08, first half, as built: the claims

The count itself waits until the code is final. What follows is what will be counted, and what counting it here first turned up.

**A claim is there because a sentence is.** `Claim.said` names the words it holds, in a guide or on a type a host reads, and `test_stats_certificate.py` fails when they are gone or give another figure. 260 claims in about 2,300 shards become 163 in 555: 90 kept,
73 new, 170 merged, retired or dropped, each named in the change record.

`[DECISION: a third kind of claim, "states" | a figure the text prints is held to its digits. The limits are held this way: they are not promises, and when one moves the text is what to change | user can veto]`

`[DECISION: a claim that no sentence states is dropped, however true | the owner asked whether the certificate is worth its time. Dropped so: the horizon's two, a comparison re-run whole, the cut stops' rates but for the second interrupt's two, most cells between two kept ones | user can veto]`

`[DECISION: the claim-read rows are two, and groundedness at four arms is dropped | it took 34.5% of the count's time, over the third it was allowed, and no sentence rests on it alone. Its last count held: 5.2% false leans of 8,000, at most 5.7%, against a stated 6%. The fast test reads groundedness at two arms on every build | user can veto]`

| The nine groups | What holds each |
|---|---|
| 1 nothing differs | `shown.alike.*`, five designs from 10 cases run once to 100 run ten times, one to nine deciding rows; `shown.choice.*`, three versions and no control |
| 2 it can call | `shown.finds.*` for the figures the guides state; the floors in `test_shown_rule_delivers.py` |
| 3 reads | `shown.no-plan.*`, 24 reads by each test; `shown.added.*` and `shown.later-aspect.*`; a rerun sized from the data in `test_simulated_looks.py` |
| 4 the interval | `shown.interval` |
| 5 hold-backs | `limit.lost.*` for what the rule for lost trials leaves; uneven repeats and a late primary in the unit tests |
| 6 the limits | `limit.rare.*`, `limit.drift.*`, `limit.lost.*`, `limit.floor.*`, `limit.size-from-control` |
| 7 the rerun size | `test_rerun_sizes_deliver.py`, on every build; no claim |
| 8 the quick bet | `quick.alike.*`, `quick.interval.*`, `quick.finds.*`, `quick.small.*`, `quick.gate.*` |
| 9 the control against itself | `test_simulated_aa_check.py`, on every build; no claim |

**Figures the guides stated that did not land.** Each was counted here through the product's functions, and the text now says what was counted:

| Where | It said | Counted |
|---|---|---|
| A rare kind of case, `open-problems.md` | up to 18% alone, 7% among nine | 16% and 2% at six runs a case, 31% and 15% at ten |
| Lost trials, `open-problems.md` | at 90%: up to 42% quick; at 95%: up to 26%, 20% and 25% | 43%; 27%, 22% and 23% |
| The same table's reach | four sizes, 0% of campaigns where both pass 80% | other sizes are worse: 19% (18.75%) at 30 cases run once (both pass 80%), 22% at 60 (both 90%), and now said |
| A 24-point drop on 1, 5 and 9 comparisons, `measuring-soundly.md`, `design.md` | 93, 78 and 68% | 95, 80 and 73% |
| Drift, `open-problems.md` | 8 to 12% and 29 to 44% | 8 to 13% and 26 to 44% |
| A floor's exact points after five and eight reads | 8.0 and 11.2% | 7.3 and 10.5% |
| An aspect that brings more readings than were foreseen, 3, 4, 6 and 10 | 4.9, 5.1, 5.5 and 6.3% | 5.4, 5.7, 6.1 and 6.6%, so past 5% from the first one too many: no longer a limit, see below |
| 5 points on cases run once, `reading-reports.md` | about 1,000 cases | 64% of comparisons at 1,000 cases where v1 passes 90%, 20% where it passes 60% |
| Strong evidence, two candidates read once, `serving.md` | up to 1.3% | up to 1.2% |

**A later aspect that brings more.** An aspect with no results yet is counted at what its declaration foresees, or at what an aspect already read is decided on if that is more. Where its first results bring more readings than that, what was called before was called among too few.

`[DECISION: the page states the higher rate there, as it does for any addition with no plan | an untrue promise on the page is not a limit to file | user can veto]` This replaces the decision under S5.

- `Counting.over_additions` counts such an aspect at that earlier number until its first comparison could be read, and its extra readings as an addition then. No call changes.
- With two readings counted on each of two aspects and one look planned, the page states 6.0, 6.7, 7.5 and 8.4% where the second brings 3, 4, 6 and 10. The counts are 5.4, 5.7, 6.1 and 6.6% of 40,000 campaigns, their upper ends at most 6.8%.
- **It happens under a plan of looks, and mostly there.** The aspect was named in time, so it joins and is called. A planned look may spend the whole 5%, so nothing absorbs the extra. With no plan the first look spends half, and the same campaign read once stays at 5%.
- The reason said "with no plan of looks", which is false there. It is now one sentence for both cases: "That is more than 5% because some comparisons joined after the first results and were not counted until then."
- The gate prints no rate, so it has none to correct.
- **Not caught:** an aspect already read that gains a reading at a later look. When it did is not stored. It adds to the rate only where another aspect took its look of the same number first. `counted.py` and `open-problems.md` say so.

**With the owner's ruling of 2026-12-25 on the word "shown" built,** no page names a 1% edge. The seven `luck.*.clear` claims are now `luck.*.shown`: luck of 5% or less, at most 5% of the time, and 5.5% on a cost, whose values never tie. The seven at 10% stay, with the new words.

**Not held by a claim or a test:** `design.md`'s "up to 13%" for the rule it rejected, and the lost-trials rows other than the two whose every failing trial is lost at 90% and 95%. They are records of what was measured.

## The final statistics review

**A choice called nothing where every case moved alike (FS1, blocking).** 20 of 20 against 0 of 20 has no interval, and the pair's call asked for one. The call now follows its own test, as a change's does, and the side is the change's own sign. The stored reason said the interval reached zero where there was none. It is now one of:

- "v1 is ahead of v2: it did better on every case, by the same amount";
- "no separation: every case read the same on v1 and v2", for two versions that tied everywhere, whose reason was false in the same way.

The page's note on a choice said an arm is ahead only where the whole interval is one side of zero. It now says "only where the gap is shown to be more than luck". That sentence moved six page goldens of the toy host, and nothing else in them. The reason moved one pinned `v3:` fingerprint, of three arms that tied on every case.

**A choice's pairs have two claims.** `shown.choice.20x6`: three versions on three aspects, 2.7% [2.5, 3.0] of 20,000. `shown.choice.7x1`: 1.7% [1.5, 1.8] of 20,000. A guard launches some of the same draws as campaigns, and the product puts the same versions ahead.

`[DECISION: the second is drawn by coin tosses, not at a high pass rate | on seven cases three versions can be told apart only where every case moves one way, so every call it counts is of the kind FS1 missed. At high pass rates versions that behave alike mostly tie, and such a move all but never comes by luck | user can veto]`

**The notes.**

- **FS3, FS6:** the texts now cover an aspect launched later.
- **FS5:** the quick path's limit is in `measuring-soundly.md`, with its figures in `open-problems.md`: 7.1% by 40 cases and 7.8% by 100, of 20,000 simulated each.
- **FS7:** `open-problems.md` quotes the certification's own counts, 4.3% and 5.5% of 40,000.
- **FS4:** the five additions are named in `MIGRATIONS.toml`, and `unfinished` in the change record, since a host may switch on it.
- **FS2** went to the other builder, with the promise.

## Status

- 2026-12-24: planned at `evals/main` 9174821bd. Nothing built, no test or simulation run.
- 2026-12-24: Chunk 01 built (3cbfe7315, f0aa6aa6b). Both questions answered by the owner the same day.
- 2026-12-25: Chunk 02 built (5113eb7a4).
- 2026-12-25: both chunks reviewed, one fix round built (2692dcd39) and verified; the six points left are built (547d6be3b).
- 2026-12-25: Chunk 03 built. The 416 files it reaches: 13,893 passed, 30 skipped, 1 failed on one loaded runner and passed on the next (below). Lint and type check pass.
- 2026-12-25: Chunk 04 built. Every evals test and every guard under `tests/enforcement/`: 40,705 passed, 40 skipped, 12 failed, all twelve the page goldens that a glossary sentence moved, taken again from that run. Two more, on which server images the tests
  name, failed on one runner and passed on the next: that runner held a stray package under `packages/` they could not read. Lint and type check pass.
- 2026-12-25: Chunks 05 and 06 built on their own branch (23a5bba82 to 9b9e05f80), merged (9ddbd3aa5), and the four tests that branch had missed fixed (d166eebe7).
- 2026-12-25: both reviewed, and the one fix round built ("The review round on Chunks 05 and 06"). Every evals test and every guard under `tests/enforcement/`, once on the round's tree before its last wording: 6 of 40,876 failed, a list of closed words, a generated file and four pinned
  texts, all mended. The run on the commit itself is in the round's report.
- 2026-12-25: the statistics verify closed nine of its eleven findings; what it left is built with the settled luck rule: the luck read on the side the change points to, a margin's switch that waits for lost trials, and the limit counted at every read. A switch advised before
  the gap is called says so.
- 2026-12-25: merged with the round on Chunks 03 and 04 ("Where the two rounds met"). Every evals test and every guard under `tests/enforcement/`, once on the merged tree: four tests and the two page goldens failed of 40,962, each by a decision named there or mended, and pass since.
- 2026-12-25: merged with what verifying Chunks 03 and 04 left ("Where the margin's looks met the bet"), then what the tests' verify left built ("What the tests' verify left"). Each new test of that section was run with the part it holds broken, and failed. The 242 files the change
  is likeliest to reach passed but for two pins the whole points move. The run of every evals test and every guard under `tests/enforcement/` on the commit itself is in the round's report.
- **The runs reported above for Chunks 01 to 03 were not every file those chunks reach.** They were about 390 of evals' 786 test files, and only some of the guards. The rest had never been run on this branch. Run now, eighteen of them failed.
  Ten were page tests pinning the old figures. Eight were faults, in the chunks before and in this one: no row for bundle shape 67, none for the new modules, a host's word ("arrival") in engine names, a glossary entry of two sentences, a range joined by hand, a figure rounded
  by hand, a closed word compared with no waiver, and a note a guard reads as late. All are fixed here, in the code wherever the code was wrong.
- **Open, found by that one failure, not fixed here.** A writer eval launches a batch's arms one after the other, in no launch group. Where the first arm has scored a case before the second is launched, that batch counts as two looks. One look too many is
  past the plan, and then nothing is decided. A real writer takes minutes and the launches are a moment apart, so only scripted arms on a loaded machine meet it (`test_writer_batched_launches.py`). The cure is one launch group a batch, which also changes how
  the arms share time and budget, so it is its own change.
- 2026-12-25: both chunks reviewed; the one fix round is built on `evals/more-than-luck-guards`. The new tests were run on the reviewed source first and failed there for the reasons the reviews gave. Four tests that were red before the round stay red on this branch, and
  `evals/more-than-luck-next` already mends them (`d166eebe7`): a glossary sentence, the length of a help page, a continuation's power, and the digest of the editor's help. That digest has to be counted again once the two branches meet, since each moves its text.
- 2026-12-25: what the two verifies left (G1 to G3, V01 to V11) is built on `evals/more-than-luck-margin`. The new tests were run on the source before it and failed there. The 697 files the change reaches and every guard were run once. What failed beyond the same four was
  expectations and goldens the decisions move, each in the table of that round, and one reader missed: the launch estimate's stricter gap was still counted at 95%. The files those touched were then run again with every guard: 19,193 passed, 1 skipped, and only the four stay red. Lint and type check pass.
- 2026-12-25: five small fixes built ("Five small fixes"). The 284 test files they reach and every guard under `tests/enforcement/`: 25,785 passed, 22 skipped. Lint and type check pass.
- 2026-12-25: Chunk 07 merged, and four leftovers built ("Four leftovers the guides' writer found"). The files they reach and every guard under `tests/enforcement/`, 26,728 tests: two failed, the held-out files to build again and one phrase the round before had moved.
  Both are mended and pass. Two tests on the server images failed on one runner and passed on another.
- 2026-12-25: the owner's wording ruling built ("One word for a gap that is called"), with what looking at its pages asked for: a pass rate that is the asked reading takes its call, no level in the head over any range of changes, and room for a margin's label. Eight pages were drawn again and read, the billing chart at full size.
  The 317 files the ruling reaches were run three times as it was built; the run of every evals test and every guard under `tests/enforcement/` on the commit itself is in the round's report.
- 2026-12-25: six faults of wording that reading those pages found are mended ("One wording for one comparison"). The eight pages were drawn again and read. The 449 test files the words reach, the golden pages among them, and every guard under `tests/enforcement/`: 33,695 passed, 36 skipped. Lint and type check pass. The whole suite runs on the merged branch.
- 2026-12-25: a quick question asked of a check of the world's state is decided ("A question asked of a check of the world's state"). No stored field moves; a store written before was read again and continued. The 450 test files the change reaches pass, but for one of the report writer's cases, which quotes a note the guides' round had reworded and is mended beside it.
- 2026-12-25: both columns headed "Called" use one word (the section of that name), over the merge with the guides. The 482 test files the three changes reach and every guard under `tests/enforcement/`: 34,261 passed, 39 skipped, 7 failed, each a page or a golden body that held the old word; they are moved and pass. Lint and type check pass.
- 2026-12-25: Chunk 07 built ("Chunk 07, as built"): the guides, the analyst's instructions and the check on retired rules. The tests that read a guide or the instructions and every guard under `tests/enforcement/`:
  16,753 passed, 19 skipped, 2 failed, both the server-image tests on runners that held a stray package under `packages/`; they pass in a clean container. Lint passes, and the type check of evals.

**Measured,** at fixed seeds, 300 campaigns a cell (`test_shown_rule_delivers.py`). The first five rows are counted on finished rows, by the arithmetic the product calls rows with; a stored campaign holds that arithmetic to the product. The last three go through the bundles,
which are assembled for every campaign a call was possible in:

| Check | Must hold | Planned | Measured |
|---|---|---|---|
| Nothing differs, nine rows, at 5%, 50% and 95% | any call in at most 5% | 1.7% | 0%, 2.3%, 0.7% |
| 24-point drop from 60%, nine rows, one declared look | at least 60% | 68% | 73% |
| 24-point drop from 90%, the same | at least 85% | 89% | 90.7% |
| 24-point drop from 60%, first read, no plan | at least 50% | 57% | 62.3% |
| Five reads with no plan, nothing differing, one row (600 questions) | at most 5% | 2.0% | 2.7% |
| Five declared aspects read as each finishes, nothing differing | at most 5%, none lost later | 5.0% at most | 1.3%, none lost (7.7% over finished rows alone) |
| One launch read after each case from the sixth, nothing differing | at most 5%, none before it finished | | 2.7%, none (9.7% called as it runs) |
| Nine aspects nobody declared, no plan, read as each arrives (1,000 campaigns) | at most 5% | | 4.9% on this seed; 4.2% over 16,000 |

- All five first rows were counted again after the fix round and did not move: a finished campaign's family is the one it was. Every floor holds.
- **A campaign read early.** Nine declared rows with results on three: the 24-point drop is found as often as at the end, 71.2% from 60%, 89.8% from 90% and 64.7% with no plan (1,000 campaigns each), and no early call was lost.

- The rule alone, 600 campaigns a cell: any call 3.0%, 0.5% and 0.3% with nothing differing; drops called 73.7%, 89.2% and 60.8%. No interval contradicted its call.
- Looks, 4,000 runs a cell (`test_simulated_looks.py`): the worst false-call rate by the last look is 3.7%, a t test with no plan. Every upper bound is under 5%.
- Broken one at a time, the read share, the family, the lost-trials rule and the interval's level each turn at least two named tests red.
- **The fix round's runs, on the pool.** Every file it reaches, 385 of them: 12,310 passed, 16 failed, 30 skipped. Two of the sixteen were faults in the build: a stopped run kept holding its rows after a relaunch had run the rest, and a quick
  row's reason said its aspect had been read on its own. The rest were expectations the decisions move, and files to generate again. Fixed, then the 125 files the fixes reach: 5,488 passed, 1 failed (a guide naming a function hosts cannot
  call), now corrected. Then every other file and the guards on pages, 311: 9,188 passed, 30 skipped. A first try of that run passed the same tests and still ended failed, on four sessions of two rented runners with no test to blame.
- Each new decision, broken on its own, turns named tests of `test_a_call_stands.py` and `test_shown_rule_delivers.py` red: the fixed family (8), the wait for unfinished runs (6), late versions under a plan (2), a stopped run another run finished (1).
- **The first build's runs.** Every file the change reaches, 384 of them: 12,286 passed, 10 failed, 30 skipped. The ten were two stale generated files, a type a public field names and no root exported, a fixture one shape too new, and six tests of the
  sentence on the stricter test's reach. Fixed; then the 74 files those fixes reach: 4,092 passed, 5 failed (the wording of two tests), 29 skipped, two that hit an `OSError` on one runner passed on another. Those two files and the rule's own:
  140 passed. Lint and type check pass.
- 2026-12-25: the claims for Chunk 08 written ("Chunk 08, first half, as built"). The count waits until the code is final.
- **Measured since,** by the claims' own counts: nine aspects added one at a time with no plan, 4.3% of 40,000 campaigns at 20 cases and 5.5% of 40,000 at 60, inside the 7.1% the page states; 24 reads with no plan, 0.5% of 20,000 on a skewed cost and none of 10,000 on a score.
- 2026-12-25: merged with the one word for a gap that is called (17cd3c0c4), and the luck claims moved to 5%. The 454 test files the merge reaches, with every guard under `tests/enforcement/`: 32,477 passed, 40 skipped. Lint and type check pass.
- 2026-12-25: **counted, and every claim holds.** 164 claims in 632 shards, 34,000 test-seconds, 16 minutes on a pool shared with other work. One shard failed on a fault in its simulation: a score's interval that has ruled every gap out is not drawn, and the simulation
  took that for impossible. It now counts as a miss at both ends, and that job was counted again (29 claims, 2 minutes). Groundedness at four arms was then dropped, which leaves 161 in 552. No certificate is committed.
- **Nearest their limits,** as the count's 95% upper end against the limit: on a quick question read once between two identical versions, called worse 2.49% against 2.5%, and any gap 4.81% against 5%; a claim check's lower end over four arms, 5.85% against 6%.
- 2026-12-25: the guides, the report kit's guides and the analyst's instructions moved to the owner's words ("Chunk 07, as built"). The guide, skill and claims tests and every guard under `tests/enforcement/`: 16,839 passed, 19 skipped. Lint and type check pass. The skill edit is not measured.
- 2026-12-25: the guides say what a quick comparison now prints, read beside five quick pages and two campaign pages ("Chunk 07, as built"). The guide, skill and claims tests and every guard under `tests/enforcement/`: 16,840 passed, 19 skipped. Lint and the evals type check pass. No skill file changed.
- 2026-12-25: the last reading of the pages is mended ("The last reading of the pages"). The 482 test files of the package it reaches and every guard under `tests/enforcement/`: 34,328 passed, 39 skipped. Two guards failed on one runner that could not read the tree, and passed on another. The release suite is red on one test, the API's growth with no minor bump, which stands until the release. Lint and the evals type check pass. The certificate is not counted again.
- 2026-12-25: the guides, the exploratory story, the migration note and the CHANGELOG entry mended after the final page review ("What the final page review found in the guides"). The guide, skill and claims tests and every guard under `tests/enforcement/`: 16,841 passed, 19 skipped. Two more,
  on the server images, failed on one runner and passed on the next, as before. Three lines went back into the CHANGELOG entry after that run, and the tests that read it were run again. Lint and type check pass. Not done: the size a page gives for a rerun, and the excerpts of sentences still changing.
- 2026-12-25: the final statistics review's blocker and its small points built, and the two claims for a choice counted alone. FS2 is the other builder's.
- 2026-12-25: the guides, the kit's generator guide, the migration notes and the CHANGELOG entry say what the redrawn pages print ("The last pass over the guides"). The guide, skill and claims tests and every guard under `tests/enforcement/`: 16,938 passed, 19 skipped; two more, on the server images, failed on the same runner as before and passed on the next. Lint passes. No skill file, test or code changed.
- 2026-12-25: the closing list built ("The closing list"), over the merge with the guides. The 483 test files it reaches and every guard under `tests/enforcement/`: 34,433 passed, 39 skipped, none failed. A run just before it failed four: a sentence over 28 words, a guide's sentence a claim cites, and the luck line on two pages whose figures only a fold holds. Each was mended in the code or the guide, not in the test.
  The release suite is red on the API's growth alone, which stands until the release. Lint and the evals type check pass. The certificate is not counted again: no claim's sentence or count moved.
- 2026-12-25: the final runs, on the merge 17e17875b. Simulations 555 passed, so every claim holds; speed tests 2 passed; the release suite is red on the API's growth alone. Two faults were found and mended after it. A chart's label column, widened that day so no label starts left of its chart on a phone, had no limit: one very long word
  left the plot a negative width. It now widens to a fifth over the column as counted, or to half the chart where that is more, and the page of hostile labels is drawn at both widths. A first limit of half the chart alone cut four real labels by up to 6 px at 390 px on one stored page, which the full rerun caught. And two guards read a virtual environment another branch's suite leaves on the pool's runners (#1697); its fix is copied here.
