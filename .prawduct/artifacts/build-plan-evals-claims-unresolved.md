---
artifact: build-plan
version: 1
scope: evals-claims-unresolved
branch: evals/claims-unresolved
base: evals/main
partition: "Chunks 01 to 04 sequential, one Opus builder in an isolated worktree reset to this branch's tip; the main session integrates on evals/claims-unresolved, runs the chunk Critic, the full suite once, the statistics certification, and cuts the .14 integration tag for Discodon."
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

**Governing principle (owner, 2026-12-11, "provenance only", superseding the word rules below):** code checks
provenance only (cited ids exist, were shown for the claim, and belong to a document of an allowed provenance); whether
the cited text supports the claim is the grader's judgement, stored and measured by calibration. Earlier wording: code checks only language-neutral structure (ids exist and were shown,
how they relate, the grader's named words stand verbatim in the cited text under Unicode-level normalization); every
linguistic judgement is the grader's, stated in its reply and stored. No language rule lives in code. A document in
French passes the same checks as one in English.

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
  evidence, and code extracts the cited text, so "quote not in passage as shown" cannot occur. Code checks
  provenance only (each cited id exists, was shown for that claim, and belongs to evidence the step may cite); whether
  the cited sentences support the claim is the grader's judgement, stored and measured by calibration (owner
  2026-12-11, provenance only). SUPERSEDED 2026-12-11 (provenance only): a value check normalized in code and a
  citation limited to adjacent ids.

## Late requirements

- **LR-6** (2026-12-11 · why: new-consumer · surfaced: 24adca511) — A stored cell graded under an earlier claim
  definition can be graded again under today's, keeping the old grade: Discodon's owner-approved AFTER re-grade of prod
  runs 01a26527 and 01a26548 (10 cells, every one with a lost ground step) needs it, and Chunk 01 moved the verifier's
  identity. Impact walk: `run/regrade.py` change; `run/rejudge.py` (`claims_due_rejudge`, the fingerprint refusal)
  change; `run/lifecycle.py` (`rejudge_result`) change; `actions/engine.py` (`result_regrade` params) change; pooling
  readers of `claim_fingerprints` (`analysis/bundle`, `analysis/lenses`) checked in the chunk; `run_remeasure` checked,
  unaffected (no model call). Found by grep on `claim_fingerprints`, `claims_due_rejudge`, `result_regrade`; a
  paraphrased restatement elsewhere may be missed.

## Scope and planning decisions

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
- SUPERSEDED 2026-12-11 (provenance only: a citation may name any number of shown ids): a citation spans at most 2 adjacent ids (Discodon suggested 2-3). Strict first: every extra id widens what a
  misbound subject can pass; the stored failure texts show whether 2 is too tight.
- SUPERSEDED 2026-12-11 (owner: code parses no language): number words in code. The grader names the value words
  as they stand in the text; code checks presence only.
- SUPERSEDED 2026-12-11 (provenance only: no subject check in any form): a subject named only by reference: the grader cites the sentence that names it (earlier in the same passage, or the
  title) by id and quotes its linking words; code checks presence only (owner, 2026-12-11).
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
- Schema (`packages/evals/src/threetears/evals/schema/models.py`, `packages/evals/src/threetears/evals/schema/versioning.py`): `GradedClaim` records unresolved, its failure text and the
  grader's last reply; `ClaimJudgeCounts` counts `unresolved_specific`; `ClaimTally`/`ClaimGrade` validators accept a
  completed step with unresolved claims; next core minor, additive.
- `readings.py`: `grounded_share` formula unchanged in words but stated over unresolved claims; add
  `grounded_share_resolved` (diagnostic) and `unresolved_share` (ranked, lower is better), both grounded-only.
- Every reader of the readings vocabulary that lists them (metrics descriptors, `packages/evals/src/threetears/evals/quick/claims.py`,
  `packages/evals/src/threetears/evals/analysis/bundle/cell_reads.py`, host vocabulary registers, docs) updated.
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
- The statistics simulations' grader stand-in (`packages/evals/tests/claim_read_support.py` and its kin) answers in ids.
- Acceptance: a whitespace, curly-quote or window-join difference cannot fail a citation; "1979" matches "nineteen
  seventy-nine"; a subject sentence plus the next sentence's value passes, 3 sentences or non-adjacent ids fail; a value
  absent from the cited sentences still fails (the Bad-arm case); module docstring states the new citation rule.

### Chunk 02b: provenance only

- Remove every word-level check from citations: value words, subject words, subject id, linking words, the adjacency
  limit, and word-boundary matching for citations. A citation names one or more shown ids of one claim's evidence.
- Code checks: each id exists, was shown for that claim, and belongs to a document of a provenance the step allows
  (ground: a `grounded_in` document the candidate was given). Malformed replies (unknown ids, claims missing or doubled)
  are repaired as now; still failing, the claim is unresolved (Chunk 01's backstop).
- The grader still states the words it relied on, stored for audit, never checked (no offsets).
- The extractor's excerpt match (locating a claim in the candidate's own output) stays.
- Provenance coordinates (owner, 2026-12-11): each evidence document stored with the SHA-256 of its exact text, and
  each sentence id with its character span [start, end) in that text, so a Hearsay statement joins a citation by code.
- Docs, docstring limits, CHANGELOG and MIGRATIONS say what code verifies (provenance) and what it does not (support).
- Decision made mid-build (the builder's, not a ruling; flagged for the boundary review): one citation's ids come from
  one piece of evidence, since `ClaimCitation` carries one ref; a citation naming ids of two pieces is sent back for
  repair, and a ground claim whose reply stays so is unresolved.
- Acceptance: "He joined that same year" cited with the earlier "1979" sentence passes; an id not shown, or from a
  document of a disallowed provenance, fails; no claim fails because of how a value or subject is written.

### Chunk 03: a stored cell is graded again under today's claim definition

- `result_regrade` grades a claim criterion again under TODAY's definition when the cell's recorded fingerprint
  (`EvalResult.claim_fingerprints`) differs from today's, whether the criterion completed, lost its ground step, or was
  lost whole. Opt-in by the caller (a new parameter), so a default re-grade's meaning is unchanged.
- Inputs are only what the cell stored: its claim evidence and documents (as `recut_claim_evidence` keeps them) and
  its case; anything today's definition needs that the cell did not store refuses the criterion by name before anything
  is written or spent. The judge is the run's recorded judge; a web budget searches on the caller's web search, as
  today.
- Report first (no `apply`): names each criterion it would grade, its recorded and today's fingerprints, and the price
  ceiling. With `apply`: the new grade, tally and fingerprint are stored, the old grade and tally are kept on a rescore
  record (never pooled, never read as current), and the cost is reported.
- The re-graded result pools only with results graded under the same fingerprint, never with the old ones.
- Writes stay conditional on what was read (`ConflictError`); an applied re-grade is idempotent.
- Decision made mid-build (integration fix round, not a ruling; flagged for the boundary review): the re-grade
  under today's definition never searches. It re-judges the web checks the cell stored, per "only what the cell
  stored" (a live search would grade an old cell against pages read today, and no web search reaches an action), which
  supersedes "a web budget searches on the caller's web search" above; `web_search` is refused under `current`. A claim
  today's grade nominates with no stored check reads unverifiable (`web_unstored`), so Discodon's re-grade yields
  fewer web-decided claims than a live search would.
- Acceptance: a completed cell with a lost ground step, graded under an older fingerprint, re-grades under today's and
  reads a grounded share; the old grade survives on the rescore record; a cell missing its stored documents refuses by
  name; report-only spends nothing and names the ceiling; a second apply changes nothing.

### Chunk 03b: the re-grade applies through the action, and pooling keys on claim definitions

- `result_regrade` (or a sibling action) APPLIES under `claims_definition="current"` as a spend-class action, the way
  the judge actions that spend do: report-first, a `max_cost_usd` cap held on the run-cap hold model, the actual cost
  returned (Discodon reaches prod only through the app).
- Run pooling keys on claim-criterion fingerprints (owner, 2026-12-11): pass^k cells and comparisons never combine
  results graded under different claim definitions; a run graded under an older one compares with nothing until it is
  graded again under today's or attested comparable (through the existing attest route if it fits). The CHANGELOG's
  "never pool" then holds as written.
- Plus the Chunk 03 Critic's findings.

### Chunk 04: the page shows the bracket

- The report page shows `grounded_share_resolved` as detail beside the grounded share (the bracket), and
  `unresolved_share` where the claim readings rank. Tufte bar: one figure leads, the bracket is disclosure.
- Acceptance: a page golden or test over a campaign with unresolved claims shows the headline, the bracket and the
  unresolved share; a campaign with none shows no bracket noise.

### Chunk 04b: the boundary review's fixes (rev-20261211T184824Z-b9c7fdf7)

- An id written in its brackets as shown (`[S3.1]`, `[W2.1]`) is that id (`check_ids`, all three steps).
- A restatement's quote is compared with earlier excerpts as an excerpt is found, spaces left out (`restates-v2`).
- A criterion a re-grade under today's definition lost, whole or its ground or web step, is graded again by the next
  call of `result_regrade_claims`. Decision (the fingerprint stays today's): that is the definition the criterion was
  graded under, and its loss pools as any loss under today's does; keeping the prior fingerprint would file a loss made
  under today's definition under the old one.
- A held re-grade awaits `refresh_prices` on its judge's client before its first call.
- Decision (N5, session lead's brief): `EvalTrace.claim_grades_replaced` counts in `CLAIM_TRACE_BYTES` and is checked
  before any spend, never kept in a bounded form. Why: the owner wants the old grade kept whole, so it is never
  trimmed or dropped; `current_claim_inputs` (every re-grade path runs it before a call) refuses by name a cell whose
  trace has no room for the grades it keeps beside a new grade the size of each it replaces, and the new grade is
  fitted to the room left (`within_the_trace`), so the store write never fails after paid calls.
- A grade lost to `unresolved_over_ceiling` keeps each unresolved claim's failure and reply, `grounded` None.
- One reader-side owner of a result's re-judge records (`rejudge_records`, `rejudge_record_kinds`): the program
  budget, the lifecycle's re-judge spend and the looks counter all read it, so a claims re-judge or re-grade is a look.
- A citation's ids are grouped by piece of evidence in code; same-piece citations with one stance merge; only a piece
  cited both for and against a claim is repaired (the `pieces` fault is gone; `twice` became `stances`). A web verdict
  still cites one window, since its record keeps one deciding window: a web fault of its own (`windows`).
- Decision (C5, session lead's, flagged for the owner): a re-graded cell's web readings rest on the original run's
  searches and windows, a known input difference from a live search under the same definition, so they never pool by
  assumption. The grade and tally record it (`web_stored`, core 15.28 additive), and `claim_definitions` reads the
  fingerprint marked `+stored-web` for such a tally. A criterion with no web budget is unaffected. Residual: a
  criterion a re-grade lost whole has no tally, so its loss reads under today's fingerprint unmarked.
- Records: CHANGELOG and MIGRATIONS 15.28 Hosts lines for `ResultView`/`SpendView`/`ResultReading`/`ResultSpend`
  gaining `claim_regrades` (and `claim_fingerprints`) and the spend read's `claim_regrades` values measure.
- `regex_unicode_data` is digested once per process.

### Chunk 05 (main session): integrate and ship

- Chunk Critic; full suite once on the pool; `test_stats_certificate.py`; then re-certify on the `.14` tree
  (`integrate/discodon-search-extract` + evals/main), tag `discodon-search-extract.14`, send Discodon the SHA.
