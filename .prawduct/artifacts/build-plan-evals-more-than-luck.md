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

**What does not change.** "Safe to switch: no worse than the margin", floors and guardrails keep the stricter test and their levels. A gap luck would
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
7. **What holds a call back.** Uneven repeats (`luck_misled`); trials not read or failed, counted at both ends of the claim; too few cases that differ. A held-back row
   stays in the family with a luck of 1, so dropping it never helps another row.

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
- **An aspect that asks no question** is in the family and keeps its "a lead" mark. It is read both ways: with one two-sided figure, hiding a drop would hide what was found.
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

- **The new bet.** On each case, bet on which way it falls, staking more where the gap is bigger: `tanh(size x |gap|)` for sizes 1, 2, 4, 8 and 16, both ways, mixed evenly. It is fair whenever the two versions behave
  alike on each case, so it may be read after every case. Simulated over 8 to 100 cases: false 2.8 to 3.6% for one candidate, 2.4 to 3.6% for two or three with the bar times the
  candidates. It decides that 24-point drop 73 to 99.5% of the time.
- **One evidence figure** serves the advice (3), the word "strong" (10) and the decision (20). With several candidates the advice and the decision need that many times more.
- **No lean on these rows.** `[DECISION: mix both ways evenly whatever the question asks | leaning "better" catches the 24-point drop from 60% 48% of the time, evenly 73%; the lean is also why strong evidence can sit beside a weak p; a gain gives up about as much | user can veto]`
- **Its interval** is the bet turned around for each possible gap. Nobody has built or measured it, so this chunk does both before it ships.
- **The exit code.** `strong-evidence-worse` is no longer raised on a row the new bet reads: the verdict now catches what it was added for. A scored primary stays on today's
  bet, where the token still does real work, so it stays there with its bar times the candidates. Without that, identical versions read after every case fail 6.6, 11.7 and 15.9% of builds for one, two and three candidates.
- **If it fails its counts,** quick comparisons stay on today's bet with the corrected token, and the guide says they are blinder than a campaign. The other chunks do not wait on this one.
- Margin questions keep today's bet for "no worse than".

## The rerun size

A pass-rate row that is not shown says how many cases would settle it, sized for the rule that will judge the rerun:

`cases = 1.1 x ((z(1 - a/2) + 0.84) x sd / gap)^2`, where `a` is 5% x the read's share / the deciding rows, `sd` is the spread of the per-case gaps and `gap` is today's gap.

The 1.1 is what the sign-flip loses to a normal test. The plain formula ran 4 to 13% short in all 16 simulated designs.

- The line says which read it sized. A campaign that can be read again gets the total for its next read, today's cases included ("N cases in all"). One whose plan is spent gets a fresh campaign's size, with one look declared.
- `separation.py` owns the arithmetic. The settle keys, the contrasts table and the launch pre-flight read it.
- Sizes for a margin, a floor or a bar do not change. Rows read by another test keep that test's size.
- The launch pre-flight states the smallest gap the campaign's own deciding rows could show, so someone about to run 20 cases learns what 20 cases can see.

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
| **Page one** | Calls appear for gaps of 15 to 30 points at 20 cases. Each quality row's words and range come from the one figure. "How sure" gives the figure of the row the call turns on, how many comparisons it was corrected over, "20 cases, each run 6 times" (never "120"), the read if it was not planned, and what is not shown. The cost line gives its luck as a number: it is not a deciding row |
| **The one sentence** | "Shown means: over these 20 cases, each run 6 times, a gap this large would turn up by luck in fewer than 1 campaign in 20 if the two versions behaved alike. It cannot speak for a kind of case the bank does not hold: with 20 cases, a kind rarer than about 1 in 7." Where versions ran at different times and the control was not run twice, it adds: "It assumes nothing else changed between the runs." |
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
| `test_aa_check.py`, `test_simulated_aa_check.py` | the control against itself is read by the bounded test | by the rule that calls arms; its family and its "met" stay |
| `test_campaign_scorecard.py`, `test_scorecard_baseline.py`, `test_page_one.py`, `test_doc_first_screen.py`, `test_code_page_luck.py`, `test_luck_words.py`, `test_luck_on_written_blocks.py`, `test_luck_range.py`, `test_luck_withheld.py`, `test_presentation_one_reading.py`, `test_analyst_facts.py`, `test_analyst_skill.py`, `test_analyst_separation.py`, `test_report_input_build.py` | today's words, or luck uncorrected beside a stricter verdict | the one figure and the new sentences |

Goldens and frozen fixtures move with the shapes, by a migration script as the last bump had: `fixtures/report_inputs`, `fixtures/report_docs`, `fixtures/looks_pages`, `fixtures/hot_path_oracle`, `fixtures/writer_cases`.

**These must not change,** and a red one stops the build: `test_simulated_switch.py`, `test_floors.py`, `test_guardrails.py`, `test_simulated_guardrails.py`, `test_simulated_equivalence.py`, `test_evidence_fingerprint.py`. A fixture's shape
number may move in them; an assertion may not.

**These keep their contract while a figure in them may move:** `test_unknown_passes.py` and `test_unread_readings.py` (no call is won by trials nobody read), and `test_shape_move_moves_no_digest.py` (its pinned digests cover the
corrected p's, so they are taken again; its other contracts stay).

About 90 test files read a better-or-worse outcome somewhere. Where one moves only because the new rule sees the gap, it is updated with the ruling cited, one by one. A move with any other cause is a defect in the build.

### New tests that run in every suite

**new** `test_shown_rule.py`: the rule on hand-worked rows. Every hold-back. Called exactly where the interval excludes zero. Each kind of row by its own test. A spent plan. Two aspects at different reads.

**new** `test_shown_rule_delivers.py`: fixed seeds through the product's own path, a few hundred campaigns a cell, 20 cases x 6, sized to stay under ten seconds.

| Check | Must hold | Simulated |
|---|---|---|
| Nothing differs, nine rows, at 5%, 50% and 95% | any call in at most 5% of campaigns | 1.7% |
| 24-point drop from 60%, nine rows, one declared look | called at least 60% | 68% |
| 24-point drop from 90%, the same | at least 85% | 89% |
| 24-point drop from 60%, first read, no plan | at least 50% | 57% |
| Five reads with no plan, nothing differing, one row | a call by the fifth in at most 5% | 2.0% |
| Quick: identical versions read after every case, one and three candidates | ever decided in at most 5% | 2.4 to 3.6% |
| Quick: 24-point drop from 60% at 20 cases | at least 65% | 73% |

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
  `[DECISION: sharpen this check with the call | left on the stricter test it cannot see a gap under 40 points, so it would vouch for calls it could never have caught; the cost is a false alarm in at most 1 campaign in 20 that runs it | user can veto]`
- `packages/evals/src/threetears/evals/analysis/gate.py`, `report/aspect/contrasts.py`: a shown drop also shown inside its margin does not fail; a spent plan says so.
- The strong-evidence token's bar times the candidates, whatever Chunk 06 finds.

Done when: `test_aa_check.py` and `test_typed_verdicts.py` hold each case both ways.

### Chunk 04: One figure behind the words

**Type:** pages. **Visual change:** yes. **Critic mode:** chunk. After 02, beside 03, 05 and 06.

- `packages/evals/src/threetears/evals/analysis/report/luck_words.py`, `report/keys/luck.py`: the bands read the corrected figure on a deciding row; a lead has a number and no word; the one sentence, written once.
- `report/doc_page/strip.py`, `doc_page/compare.py`, `doc_page/words.py`, `report/verdict.py`, `report/campaign/scorecard.py`, `report/parts/full_results.py`, all under `packages/evals/src/threetears/evals/analysis/`: page one, "How sure", the scorecard, the full results. The scorecard's rule that "worse" means a broken floor goes.
- The analyst's fact list: a clear lead left unsaid is still a fact, named as a lead.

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

- **A kind of case the bank lacks.** If one version collapses on a rare kind of case, "better" is false up to 18% of the time for one question and 7% in a family of nine. More cases do not cure it. The one sentence is the guard, and the owner accepted this.
- **Runs that drift.** The same version 3 points off between runs is falsely called 8 to 12% of the time at 20 cases and 29 to 44% at 100, read alone. The guard is the control run twice, and the page says when it was not.
- **A plan with a data-sized top-up** holds by a thin margin: 4.6% [4.3, 5.0]. If the count goes over 5%, only plans in fixed batches are said to hold.
- **A candidate added after the first read** joins a larger family, but the earlier rows were read in a smaller one. The excess should be small. It is counted (claim 3). If it passes 5%, adding a candidate counts as a read.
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

- **A launch that was stopped and taken up again is two looks.** The count is today's: a cancel, or a run out of its budget, leaves results there to read. It only fed a caveat until now. It now spends the plan, and past the plan nothing
  is called: a campaign planned for one look calls nothing if its launch ran out of budget and was resumed. **For the owner,** with Chunk 03's words for a spent plan: `[OPEN: keep the count | count a budget stop with its take-up as one look, since nobody chose to stop on the data]`
- Looks that were never recorded are read as the first look, and a count known to be too low is read as it stands. Either charges a read too little; the page says the count is short.
- The certificate's take-up claims now include looks past their plan, which call nothing. They hold more loosely.

**Shapes and fixtures**

- The bundle shape moved once, in Chunk 02. A `v2:` fingerprint is still taken over shape 66, so the stored version-2 analyses verify with their assertion unchanged.
- `fixtures/report_inputs/migrate_bundle_shape_67.py` moved the frozen files. Each keeps the verdicts it was frozen with. Rung 5's cases took new ids, so its recordings were filed again under them; nothing was sent to a model.

**Tests**

- `test_luck_decides_nothing.py` became `test_what_each_test_decides.py`. `test_shown_rule.py` and `test_shown_rule_delivers.py` are new.
- Of the files that must not change, one assertion did. `test_guardrails.py` held that on a quality question no judged dimension is a lead. Question 1's answer makes one a lead unless it is declared to decide, so the test now holds both. It is
  about leads, not guardrails, and no guardrail's reading moved. In `test_floors.py`, `test_guardrails.py`, `test_simulated_guardrails.py` and `test_evidence_fingerprint.py` a fixture now asks about cost, or declares what decides, or puts back what version 2
  held. Their other assertions stand.
- Every other edited test cites the ruling where a rule it pinned changed. Most declare one planned look, or expect a figure doubled by a first look with none planned.

## Status

- 2026-12-24: planned at `evals/main` 9174821bd. Nothing built, no test or simulation run.
- 2026-12-24: Chunk 01 built (3cbfe7315, f0aa6aa6b). Both questions answered by the owner the same day.
- 2026-12-25: Chunk 02 built. Not reviewed by the Critic yet: both chunks go to review together, and Chunk 03 waits for it.

**Measured,** through the product's own path at fixed seeds, 300 campaigns a cell (`test_shown_rule_delivers.py`):

| Check | Must hold | Planned | Measured |
|---|---|---|---|
| Nothing differs, nine rows, at 5%, 50% and 95% | any call in at most 5% | 1.7% | 0%, 2.3%, 0.7% |
| 24-point drop from 60%, nine rows, one declared look | at least 60% | 68% | 73% |
| 24-point drop from 90%, the same | at least 85% | 89% | 90.7% |
| 24-point drop from 60%, first read, no plan | at least 50% | 57% | 62.3% |
| Five reads with no plan, nothing differing, one row (600 questions) | at most 5% | 2.0% | 2.7% |

- The rule alone, 600 campaigns a cell: any call 3.0%, 0.5% and 0.3% with nothing differing; drops called 73.7%, 89.2% and 60.8%. No interval contradicted its call.
- Looks, 4,000 runs a cell (`test_simulated_looks.py`): the worst false-call rate by the last look is 3.7%, a t test with no plan. Every upper bound is under 5%.
- Broken one at a time, the read share, the family, the lost-trials rule and the interval's level each turn at least two named tests red.
- **Runs, on the pool.** Every file the change reaches, 384 of them: 12,286 passed, 10 failed, 30 skipped. The ten were two stale generated files, a type a public field names and no root exported, a fixture one shape too new, and six tests of the
  sentence on the stricter test's reach. Fixed; then the 74 files those fixes reach: 4,092 passed, 5 failed (the wording of two tests), 29 skipped, two that hit an `OSError` on one runner passed on another. Those two files and the rule's own:
  140 passed. Lint and type check pass.
- **The statistics certificate is stale** and is not rebuilt here (Chunk 08).
- **Not measured yet:** a candidate added after the first read, and more than four looks on a row read by the t test or the bounded test. Both are Chunk 08's counts.
