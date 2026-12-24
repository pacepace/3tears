---
artifact: build-plan
version: 1
scope: evals-extraction-drops-1478
branch: evals/extraction-drops-1478
base: evals/main
partition: "One chunk, one Opus builder in an isolated worktree reset to this branch's tip; the main session integrates on evals/extraction-drops-1478, runs the Critic, the evals suite, the statistics certification, merges into evals/main and the Discodon integration line, and cuts discodon-search-extract.22."
last_validated: 2026-12-14
lifecycle: completed
archived: 2026-12-15
maintained: false
---

> **Archived — no longer maintained.** This plan records what was built, not what will be. Do not edit it to reflect later changes; write those where they are true.

# Build plan: an unrepairable extracted claim is dropped and counted, not the cell's criterion lost (#1478)

## Goals

**Response taken:** Proceed, citing #1478 and Discodon's confirmed design (2026-12-14). Discodon relays the owner's
approval (2026-12-14); the owner's own confirmation is asked in this session and goes to `.prawduct/owner-rulings.md`
when given. The tag push waits on it.

**Problem:** `ClaimExtractor.extract` (`packages/evals/src/threetears/evals/kernel/claims/extraction.py`) raises
`ClaimGradingFailed(loss="repair_budget_spent")` when one listed item still fails its checks after the repair rounds,
or when a round would ask more items again than `max_items_per_cell` leaves. One unrepairable item of 30-50 loses the
cell's whole claim criterion. Discodon prod result `f7562d00-809e-5cc6-99c1-90fba6b843aa` lost `research.claims` so on
both attempts, leaving its C arm at n=4 of 5. In a two-model comparison, a model whose phrasing trips the extractor
more often loses cells quietly, a bias the report cannot see. The ground step stopped doing this in `.14`
(`build-plan-evals-claims-unresolved.md`); extraction has no such path. The stored result also does not say which step
raised a criterion's loss.

**Success:**
- An item still failing its checks after its repair rounds, or one the step's repair budget leaves un-asked (a round
  asks what the budget holds, in list order, as the ground step does), is **dropped**: the extraction completes
  without it. A later item whose `restates` then names no single earlier claim is dropped with it (no repair round
  for it); repeat until nothing more drops.
- Each dropped item is stored on the grade (`ClaimGrade`) for audit: its segment, the model's claim text and excerpt as
  given, its tags (scope, specific, hedged, attributed), its `restates` quote, and the failure its last check named.
- The tally counts dropped items cell-wide (not per judge key: a dropped item has no verdict and no judge):
  `dropped` (every dropped item) and `dropped_specific` (dropped world items the extractor tagged asserted and
  specific, the grounded share's population). A tally written before this minor reads 0 for both, which is true: under
  the old rule any dropped item lost the criterion.
- Readings, where the ground step stands (`ground_read`):
  - `<c>_grounded_share` (lower bound): `grounded_specific / (asserted_specific + dropped_specific)`.
  - `<c>_grounded_share_resolved` (upper bound): unchanged, `grounded_specific / (asserted_specific -
    unresolved_specific)`; dropped items are left out.
  - `<c>_unresolved_share`: `(unresolved_specific + dropped_specific) / (asserted_specific + dropped_specific)`.
- A new diagnostic reading `<c>_dropped`: the count of dropped items, read wherever the tally is read (not only where
  the ground step stands), so a reader can compare drops per arm.
- The ceiling: when a cell's dropped items exceed max(10% of the items listed, 2), extraction still raises
  `repair_budget_spent` (no new loss value).
- `ClaimGradingFailed` carries the step that raised it: `extraction` or `truth` (the verify step whose failure still
  costs the criterion), or None where no claim step raised it (cost cap, deadline, trace limits, provider and port
  failures). `EvalResult.claim_failure_steps: dict[criterion, step]` records it beside `claim_failures`, additive,
  holding only criteria whose loss a step raised; a result written before this minor has none, and none is
  back-filled. Every writer of `claim_failures` (judge phase, re-judge, re-grade) writes or clears the step with it.
- The extractor's identity moves (the listing rule changed), so a grade made under the old rule never pools with one
  made under the new, and `result_regrade` can grade a stored cell again under today's definition.

**Decisions (mine, flagged for the boundary review; Discodon confirmed 1-5):**
1. The extractor docstring's rule "a failing item is never dropped or downgraded, since dropping the claims a model
   found hardest to quote would bias every reading" is reversed. The bias it names is now carried in plain view: a
   dropped item stays in the grounded share's denominator (the lower bound), the upper bound leaves it out, and the
   per-cell drop count is a reading. The docstring states the new rule and why.
2. A dropped item keeps the extractor's own tags: its fault is its excerpt or its `restates` quote, never its tags.
3. The ceiling is over all items listed (any scope), the extraction's own population, apart from the ground step's.
4. The step vocabulary is `extraction` and `truth` only. Discodon's ask named ground; since `.14` a ground or web
   failure is a step loss in the tally (`ground_loss`, `web_loss`), never the criterion's, so it cannot appear there.
5. No new loss name: past the ceiling the loss stays `repair_budget_spent`, now with its step.
6. The truth-dependent readings (`false_per_unit`, `false_share`, ...) do not take drops into account; their docs say
   that with drops each is read over the claims kept.

**Out of scope:** ground and web behaviour; back-filling a step on stored results; re-grading `f7562d00` (held by
Discodon unless the owner says otherwise).

**Level:** Medium: stored schema (core minor 15.33, additive), a reading added and two re-stated, the extractor's
repair loop, the loss record.

## Build Chunks

### Chunk 01: extraction drops past repair, the tally and readings count drops, a loss names its step

- `packages/evals/src/threetears/evals/kernel/claims/extraction.py`: the repair loop as in Success; `extract` returns the kept claims and the dropped items (a small
  result type; update every caller). Module docstring's "Repair, not refusal" paragraph states the new rule (Decision 1).
  Identity moves.
- `packages/evals/src/threetears/evals/kernel/claims/failures.py`: `ClaimGradingFailed(..., step=...)`; the extractor and the verifier's truth step pass theirs.
- Schema (`packages/evals/src/threetears/evals/schema/models.py`, `packages/evals/src/threetears/evals/schema/versioning.py`, core minor 15.33, additive): a stored dropped-item model on
  `ClaimGrade`; `ClaimTally.dropped`, `ClaimTally.dropped_specific`; `EvalResult.claim_failure_steps` with a validator
  that its keys are criteria in `claim_failures`; a step vocabulary read as known-unless-newer-minor, as
  `StoredClaimLoss` is.
- `packages/evals/src/threetears/evals/kernel/claims/readings.py`: the formulas above; `<c>_dropped` described as a diagnostic; module docstring's R2/R2b paragraphs
  say how drops count.
- Every reader of the readings vocabulary and of `claim_failures` updated (metrics descriptors, `packages/evals/src/threetears/evals/quick/claims.py`,
  `packages/evals/src/threetears/evals/analysis/bundle/` evidence and cell reads, `packages/evals/src/threetears/evals/analysis/reporting.py`, host vocabulary registers, the served tool
  bytes if they list readings, docs under `packages/evals/docs/`).
- CHANGELOG `## Unreleased` and the 15.33 MIGRATIONS note: what a host sees (the new fields, the new reading, the two
  re-stated readings, the loss's step); nothing a host must change to keep working.
- Acceptance (unit tests, one proof per behaviour):
  - a cell of 30 listed items with one excerpt that no repair fixes keeps its criterion, `dropped == 1`, and the
    dropped item round-trips through storage with its failure;
  - an item past the step's repair budget is dropped un-asked, in list order;
  - a `restates` naming a dropped item drops that item too, and nothing else;
  - 3 dropped of 20 listed loses the criterion `repair_budget_spent` with step `extraction`; 2 of 6 keeps it (floor 2);
  - the readings: lower bound, upper bound and unresolved share computed over a tally with drops and unresolved
    claims together; `<c>_dropped` read on a criterion without `grounded_in`;
  - a truth-step loss records step `truth`; a cost-cap loss records no step;
  - a result stored at 15.32 reads with no `claim_failure_steps` and zero drops.
