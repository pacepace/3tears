---
artifact: build-plan
version: 1
scope: evals-report-luck
branch: evals/luck-final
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

## Contract between the chunks (2026-12-22, fixed before they were built side by side)

Names every chunk builds against; the agent's design unless marked. A chunk that finds one wrong says so, and does not quietly build another.

- **Words** (`analysis/report/luck_words.py`, built): bands, tag, share, verdict, the one explaining line, and `RETIRED_UNDECIDED`.
- **Figure-key filters** (chunk 02): on a key ending `.luck`, `|said` prints "6% of the time", `|tag` "likely", `|band` is not offered. A key
  `...contrast.<arm>.<measure>.verdict` prints the luck verdict's words where the contrast holds a luck.
- **`ReportDoc.compare`** (chunk 03): `{arms: [1-2 arm ids], measures: [1-2 measure keys]}`, what page one's table compares with the control. Code draws the
  table: one row per aspect, arm and measure; columns the aspect, the control's value, the arm's value, "Luck alone would do this", "So". The owner's
  specimen shows pass rates; a second measure (cost, where the headline rests on it) is the agent's addition.
- **`ReportDoc.also_tested`** (chunk 03): one line on the arms page one's table leaves out; null for none.
- **Decision slots** (chunk 03): the vocabulary gains `what_explains_it` ("What explains it", or the analyst's own lead-in through the entry's
  optional `title`, "Why it costs more"), `in_its_favour`, `against_it`. Page one shows at most four entries, each short (a cap on the rendered text).
- **Headline**: at most 90 characters as rendered. **Lede**: optional, one sentence.
- **Caveats** (chunk 03): code ranks them; at most two on page one under "Before relying on this", the rest folded under their count, in rank order.
- **Arm names**: prose names an arm by its name alone; the letter tag stays in tables and charts, where it is looked up.
- **Cost by source** (chunk 04): `cost_sources` on the report input, per aspect and arm: `{candidate, inner_agent, external}` in dollars per reply, with
  coverage; keys `aspects.<aspect>.cost_source.<arm>.<source>`; the reader names are "its own calls", "models its tools call", "paid tools".
- **Editor facts** (chunk 04): `clear_difference_unsaid` (a clear exploratory difference on a compared arm the page neither cites nor omits with a reason)
  and `cost_unexplained` (a cost gap the page cites with no source named).

## Chunks

### Chunk 01: The luck figure, and every comparison on each aspect
- `luck_p` in `packages/evals/src/threetears/evals/analysis/luck.py` (built in the statistics module, moved out so that module stays as certified), exact where it can be. `Contrast.luck` on the report input for corrected contrasts, and `ReportInput.exploratory`: every other
  measure and judged dimension against the control, aspect by aspect, with its delta, interval and luck. Figure keys and `contrasts_list` read both.
- Done when: on round B's stored bundle the figures equal the hand computation (Haiku under 0.1% on arrival and queue; 1214 5.5% and 16%; the transcript lean
  on each aspect), and simulated identical arms fall under 5% no more than 5% of the time.

### Chunk 02: The page says it
- The bands' words, tags and the one-line explanation in code, printed by the blocks and tables of a written report in place of "cannot tell apart" and
  "not separated". The code-only campaign page is chunk 07, after the live rewrite: a reader meets both, but the rewrite does not wait on it.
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

### Chunk 05b: The appendix reads as a record, not a dump
- The full-results half of a written page: every table folded under a one-line summary, rows that are zero or alike in every arm gathered in one line, the
  luck beside each comparison, and settings printed as a person would say them, never raw JSON.
- Done when: round B's appendix opens as a short list of folds, and nothing the input holds is dropped.

### Chunk 06: One live rewrite of round B's report
- Discodon's owner approved one, at a $10 cap. Graded against the specimen.

### Chunk 07: The code-only campaign page says it too
- `packages/evals/src/threetears/evals/analysis/report/campaign/` and `packages/evals/src/threetears/evals/analysis/report/aspect/` print the luck words where a comparison holds its per-case values.
- Done when: a campaign with no written report prints neither retired phrase where a luck is held.

partition: chunks 02, 03, 04, 05 and 05b in parallel, one worktree each, off this commit; the main session integrates here; 06 waits on all, 07 follows it.

## Status
- **Chunk 01 built.** On round B's stored bundle the input reads: Haiku 0.003% (arrival) and 0.03% (queue); 1214 100%, 5.5% and 16.7% on character, arrival and
  queue; the transcript lean 2.3%, 0.17% and 1.3%. Each aspect's exploratory list for 1214 leads with production cost; on arrival, unreadable speech and "written
  for the ear" follow, both 0.01% or less: the difference the first report never mentioned.
- Shares of a case's trials are counted exactly at any number of cases. A normal curve past 16 cases read 4.5% where the exact share was 5.8%, so it is used only
  for values on no shared step (costs, times).
- For chunk 02: a tiny luck must print as "under 0.1%", never "0.000145%", and a verdict cell still reads the engine's `not_separated`.
- #1634 (`levers_effects` on a setting only a candidate states) is fixed on this branch, 6189ad024.
- **Chunks 02, 03, 04, 05 and 05b built** side by side on 2026-12-22 and merged here; three reviewers read the specimen (a decider, a statistician, other
  report shapes) and their findings went back to each chunk in one round.
- **Chunk 06 done.** The one approved rewrite of round B's report cost $4.19 and ended stored with one should-fix open; all four faults of the first report were
  fixed. Its files were lost with the devcontainer on 2026-12-23; Discodon's records hold the grade.
- **Chunk 07 built.** The code-only campaign and aspect pages, the quick print and the exit line say the luck words.
- **Work past the plan's chunks, on the same branch.** Two more approved reports on other campaigns showed gaps, each fixed here: a campaign with no control
  gets a comparison and a page one; an arm is named by what it was set to and the campaign's own question leads the page; no check reads a document's words
  (owner ruling 3tears#940). The second report was false on its first write and right on its second; the third was right against its key.
- **2026-12-23.** The luck figure has 34 certified claims (`FOR_A_READER` beside `DECIDES`, together `COUNTED`). `evals/main` at 2f622813b is merged in. The
  certification ran once on that tree: 257 of 257 claims hold. Open with the owner: withholding the figure at trials uneven by one and a half times, where it
  is too eager; and the merge into `evals/main`.
