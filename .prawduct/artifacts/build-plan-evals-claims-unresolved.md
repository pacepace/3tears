---
artifact: build-plan
version: 1
scope: evals-claims-unresolved
branch: evals/claims-unresolved
base: evals/main
partition: "Chunks 01, 02 and 03 sequential, one Opus builder in an isolated worktree reset to this branch's tip; the main session integrates on evals/claims-unresolved, runs the chunk Critic, the full suite once, the statistics certification, and cuts the .14 integration tag for Discodon."
last_validated: 2026-12-11
---

# Build plan: an unrepairable citation leaves its claim unresolved, not the cell's ground step lost

## Goals

**Response taken:** Proceed, citing the owner's rulings of 2026-12-11 (claims ground step; claims citation format,
relayed by Discodon) in `.prawduct/owner-rulings.md`, and the 2026-10-23 good-intent principle (a check whose only effect is to force a costly
rerun becomes a disclosure).

**Problem:** the claims verifier's ground step (`kernel/claims/verification.py`, `_run_step("ground")`) raises
`ClaimGradingFailed(loss="repair_budget_spent")` for the whole step when any one claim still fails its checks after its
repair rounds, or when the cell's repair items run out. A cell of ~50 asserted claims with per-claim structural pass
rates in the high 90s keeps the step about a third of the time (0.98^50), so `<c>_grounded_share` is structurally
unreachable on research-heavy cells. Prod (Discodon run 01a26527, career-arc template, judge gpt-6-luna): every graded
cell lost it, with 1, 1 and 3 of ~50 claims unresolved. This blocks Discodon's career-arc known-answer check (Bad must
read below C on the grounded share).

**Success:**
- A claim whose ground answer still fails after its rounds, or that the cell's repair budget leaves un-asked, is
  **unresolved**: the ground step completes, and the claim is not grounded.
- Each unresolved claim's failure text (the check it failed, as the repair prompt names it) and the grader's last reply
  for it are stored on the grade, not only logged.
- `<c>_grounded_share` (ranked, headline) counts unresolved claims as not grounded: in the denominator, not the
  numerator. This is the lower bound.
- `<c>_grounded_share_resolved` (diagnostic, the upper bound): grounded over asserted specific claims less unresolved
  ones. Shown as detail beside the headline, never as an equal figure.
- `<c>_unresolved_share` (ranked, lower is better): unresolved over asserted specific claims, so grader noise is read
  apart from grounding.
- The step is still lost, under a loss of its own, when a cell's unresolved claims exceed max(10% of its asserted
  specific claims, 2 claims). A broken grader stays visible.
- A truth-step repair failure is unchanged (it still costs the criterion).

- The cause is fixed, not only absorbed: a citation names sentence or row ids that code numbers when it renders
  evidence, and code extracts the cited text, so "quote not in passage as shown" cannot occur. The value check is
  normalized in code (casefold, whitespace, quote and dash characters, numbers against number words). A citation may
  span adjacent ids, so a subject named in one sentence and its value in the next can be cited together. No model
  judges claim presence (ruling 2026-09-22).

**Out of scope:** a classifier or second model judging support. The truth step's repair rule (a truth failure still
costs the criterion). Discodon's template. The before/after unresolved rate on prod cells is Discodon's re-grade
(`threetears.evals.run.regrade`) on its data and keys, at the owner's spend.

**Decisions made in planning (mine, flagged for the boundary review):**
- The ceiling counts asserted specific claims only, the grounded share's own population; an unresolved claim that is
  not asserted specific (hedged, attributed) is still stored unresolved but neither counts toward the ceiling nor any
  share.
- One citation format for both steps: the truth step cites by id too. The rule "a citation names a value and its
  subject, in one sentence or row" is shared today, and two formats would be two checkers and two prompts to keep in
  step; a truth-step misquote also costs the whole criterion, which is worse than the ground step's loss.
- A citation spans at most 2 adjacent ids (Discodon suggested 2-3). Strict first: every extra id widens what a
  misbound subject can pass; the stored failure texts show whether 2 is too tight.
- Number words: integers and year forms ("nineteen seventy-nine", "two thousand and five") in code, no new dependency.
- Chunk order: the backstop lands first, so its commit can measure the unresolved rate under the old format, before
  the format change.
- Reading names: `grounded_share_resolved` sorts beside the headline; `unresolved_share` names what it counts.
- Stored shapes change additively under the next core schema minor (learning: a minor a consumer pinned is shipped,
  never reshaped). A tally written before the minor reads 0 unresolved, which is true: under the old rule a cell with
  any unresolved claim lost the step.

**Level:** Medium-large: stored schema, a ranked-reading addition, the verifier's repair loop, the report page.

## Build Chunks

### Chunk 01: the ground step keeps unresolved claims

- `verification.py`: the ground step's repair loop marks a claim unresolved when its rounds or the cell's items run
  out, instead of raising; the ceiling raises with a new loss (name it in the `ClaimLoss` vocabulary and its docs).
  The truth step's path is untouched. The module docstring's "Repair, not refusal" and "Truth and groundedness fail
  apart" paragraphs say the new rule.
- Schema (`schema/models.py`, `schema/versioning.py`): `GradedClaim` records unresolved, its failure text and the
  grader's last reply; `ClaimJudgeCounts` counts `unresolved_specific`; `ClaimTally`/`ClaimGrade` validators accept a
  completed step with unresolved claims; next core minor, additive.
- `readings.py`: `grounded_share` formula unchanged in words but stated over unresolved claims; add
  `grounded_share_resolved` (diagnostic) and `unresolved_share` (ranked, lower is better), both grounded-only.
- Every reader of the readings vocabulary that lists them (metrics descriptors, `quick/claims.py`,
  `analysis/bundle/cell_reads.py`, host vocabulary registers, docs) updated.
- CHANGELOG `## Unreleased` entry (Changed / Hosts: new readings, new loss name, stored fields).
- Acceptance: a cell with 1 of 50 unresolved keeps the step and reads 49/50-style lower bound, the resolved upper bound
  and a 2% unresolved share; 3 of 6 loses the step with the new loss; 2 of 6 keeps it (floor of 2); truth repair
  failure still loses the criterion; failure text and reply round-trip through storage.

### Chunk 02: cite by id, normalized and adjacent

- Evidence rendering numbers each passage's sentences or table rows (`S13.4`-style ids under the passage's ref; key
  facts keep their K refs with line ids), with the sentence splitter that already defines the one-sentence rule.
- Both steps' reply formats name ids for the subject and value instead of a quote with spans; code extracts the text
  and checks: every id exists in evidence shown for that claim, ids are one id or 2 adjacent ids of one passage, the
  subject and the value stand in the extracted text under the normalization. Repair prompts name the failed check
  against ids.
- The stored citation keeps the ids and the extracted text (what a reader and the report quote), additive in the same
  core minor as Chunk 01.
- The statistics simulations' grader stand-in (`tests/claim_read_support.py` and its kin) answers in ids.
- Acceptance: a whitespace, curly-quote or window-join difference cannot fail a citation; "1979" matches "nineteen
  seventy-nine"; a subject sentence plus the next sentence's value passes, 3 sentences or non-adjacent ids fail; a value
  absent from the cited sentences still fails (the Bad-arm case); module docstring states the new citation rule.

### Chunk 03: the page shows the bracket

- The report page shows `grounded_share_resolved` as detail beside the grounded share (the bracket), and
  `unresolved_share` where the claim readings rank. Tufte bar: one figure leads, the bracket is disclosure.
- Acceptance: a page golden or test over a campaign with unresolved claims shows the headline, the bracket and the
  unresolved share; a campaign with none shows no bracket noise.

### Chunk 04 (main session): integrate and ship

- Chunk Critic; full suite once on the pool; `test_stats_certificate.py`; then re-certify on the `.14` tree
  (`integrate/discodon-search-extract` + evals/main), tag `discodon-search-extract.14`, send Discodon the SHA.
