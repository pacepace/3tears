---
artifact: build-plan
version: 1
scope: evals-report-luck
branch: fix/report-writer-round-b
last_validated: 2026-12-22
---

# Build plan: a report says how likely luck is, once, in plain words

## Goals

The owner read the first finished report of a declared campaign (Discodon's Kairo round B, 2026-12-22): the call was right, but the caveats were a wall, the
headline long, and every finding read "X by N points, but the evidence cannot tell them apart". Their words and the approved page one are in Discodon's
`.prawduct/owner-rulings.md`, 2026-12-22, "the luck figure, three bands and a short page one, for every report": "please also be sure this kind of thinking and
logic is in the instructions used for the report, so we don't just do a one time fix of this particular report".

So each rule lands in three places: **the figures** code computes, **the instructions** the analyst and the editor read, and **the checks** that refuse a page
that breaks it.

## What is true today

- A pass rate is decided by the bounded test by betting, valid for the mean of any distribution on [0, 1]. At 20 cases it rarely decides: 2 of 120 against
  31 of 120 read p 0.047 raw, 0.19 corrected, "cannot tell apart".
- The **luck figure** answers another question: if both arms were the same model, how often would the gap be at least this big? Under that null, each case's
  difference is as likely to have either sign, so the paired sign-flip is exact. On that same comparison it is below 0.1%.
- `smalln-report.md` point 5 rejects the sign-flip as a test of the **mean** on skewed graded values (17.7% false at n = 6). That finding stands. The luck figure
  is never offered as that test: the engine's verdicts, gates, floors and early stopping keep the bounded test.

## Rules

- **The figure:** "luck alone would do this N% of the time". Never "N% chance this is a coincidence": the figure does not measure that.
- **Three bands:** under 1%, clear; 1% to 10%, likely; over 10%, could easily be chance. High luck is never "the same".
- **Said once:** the bands are explained in one line near the top. After that a finding carries a tag, "(likely)".
- **Page one:** a short headline, the comparison table, what explains the result, what favours each side, and at most two caveats, those that could reverse the
  call. The rest fold, most important first.
- **Uncorrected:** the figure is per comparison. The one line says that among many comparisons a few look unlikely by luck alone.

## Chunks

### Chunk 01: The luck figure, and every comparison on each aspect
- `luck_p` in `analysis/stats.py`, exact where it can be. `Contrast.luck` on the report input for corrected contrasts, and `ReportInput.exploratory`: every other
  measure and judged dimension against the control, aspect by aspect, with its delta, interval and luck. Figure keys and `contrasts_list` read both.
- Done when: on round B's stored bundle the figures equal the hand computation (Haiku under 0.1% on arrival and queue; 1214 5.5% and 16%; the transcript lean
  on each aspect), and simulated identical arms fall under 5% no more than 5% of the time.

### Chunk 02: The page says it
- The bands' words, tags and the one-line explanation in code, printed by the blocks and tables of a written report in place of "cannot tell apart" and
  "not separated". The code-only campaign page follows, since a reader meets both.
- Done when: no block of round B's report prints either phrase, and each verdict cell agrees with its luck.

### Chunk 03: Page one
- Caveats ranked by code (could reverse the call, then touches the deciding evidence, then the rest), at most two shown, the rest folded. A headline cap a
  reader takes in at once, checked. No arm label printed where its short name is (#1632).
- Done when: round B's page one matches the approved specimen's shape.

### Chunk 04: What explains the cost, and what was late
- Cost by source (the model's own calls, tools it called, an inner model) per arm and aspect on the report input. Late criteria name their aspects.
- Done when: round B's input shows fact-checking and search carrying 1214's extra cost, and queue discipline is not called late.

### Chunk 05: The instructions
- `statistics.md`, `principles.md`, `writing.md`, `stories.md`, `editor.md`, `SKILL.md` and the exemplars teach the rules above. The analyst must read
  `exploratory` for clear differences on both sides before drafting, and say what explains a cost gap before naming a host. The editor scores both. A ledger entry.
- Done when: no instruction still asks for "cannot tell apart", and the skill's tests hold the new rules.

### Chunk 06: One live rewrite of round B's report
- Discodon's owner approved one, at a $10 cap. Graded against the specimen.

## Status
- **Chunk 01 built.** On round B's stored bundle the input reads: Haiku 0.003% (arrival) and 0.03% (queue); 1214 100%, 5.5% and 16.7% on character, arrival and
  queue; the transcript lean 2.3%, 0.17% and 1.3%. Each aspect's exploratory list for 1214 leads with production cost; on arrival, unreadable speech and "written
  for the ear" follow, both 0.01% or less: the difference the first report never mentioned.
- Shares of a case's trials are counted exactly at any number of cases. A normal curve past 16 cases read 4.5% where the exact share was 5.8%, so it is used only
  for values on no shared step (costs, times).
- For chunk 02: a tiny luck must print as "under 0.1%", never "0.000145%", and a verdict cell still reads the engine's `not_separated`.
- #1634 (`levers_effects` on a setting only a candidate states) is fixed on this branch, 6189ad024.
