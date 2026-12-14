---
artifact: build-plan
version: 2
scope: evals-rulings-1129
branch: evals/rulings-20261129
base: evals/main
working-branches: []
last_validated: 2026-11-29
depends_on:
  - artifact: api-contract
  - artifact: data-model
governed_by:
  - artifact: project-preferences
    dispositions:
      - "leading underscores are a stability contract → conforms"
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms"
      - "test fakes declare parity → conforms"
      - "lockstep family versions → conforms: no version bump"
      - "delegation (owner 2026-11-22; owner 2026-11-29: subagents and an integration branch) → conforms: see partition"
partition: "3 builder delegates (Opus) in isolated worktrees, one per chunk, all from evals/main 4ec47911a; one integrator delegate (Sonnet) holds evals/rulings-20261129, merges each builder, runs the unit suite and the one stats certification on the pool; the main session reviews (Critic) and lands: evals/main, then integrate/discodon-search-extract tag .5, then asks Discodon to move its pin"
---

# Build plan: the 2026-11-29 eval rulings

## Goals

**Response taken:** Proceed, citing the owner's rulings of 2026-11-29 relayed by Discodon (`owner-rulings.md`), and
the owner's direction the same day: subagents, an integration branch, land everything in the release Discodon pins.
Temporary ruling in force: velocity over stability (breaking changes allowed, less process).

**Product:** Discodon, the one production host, gets three engine capabilities it would otherwise build host-side.

**Decisions made mid-build:**
- Added mid-build (Discodon, 2026-11-29): 18 names Discodon's production code imports, still provisional, promoted to stable/host-contract, and Discodon's import list re-recorded at its integrated head; it lands in the same tag.

## Build Chunks

### Chunk 01: The large analysis and report-snapshot documents are split

- **Description:** `eval_analysis` and `eval_report_snapshot` documents of 6–15 MB are stored as single rows (prod
  evidence: pacepace/discodon#3723; ruling on discodon#3287). Split them so no single stored document grows with the
  report, with existing documents upgraded through the package's own document-versioning path.
- **Depends on:** none
- **Deliverables:** the new document shape(s), the write and read paths, the upgrade of stored documents
- **Tests:** a large analysis round-trips; no stored row exceeds a stated bound; an old-shape document reads
- **Acceptance criteria:** reads and writes return what they did; the largest stored row no longer scales with the report
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed

### Chunk 02: The label queue ranked by judge disagreement, and a person's rating

- **Description:** An operation returning the label queue ranked by judge disagreement, and the action contract for a
  person's rating (ruling on discodon#2752, option A). Only the owner labels; a person-confirmed LLM draft is its own
  tier. A host's one blind page serves it and D2's ~20-pair blind read (3tears#1295).
- **Depends on:** none
- **Deliverables:** the queue operation and action; the rating action contract with its tiers
- **Tests:** ranking by disagreement; tiers kept apart; the blind read's pairs served from the same contract
- **Acceptance criteria:** a host builds only an authenticated route and one blind page
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed

### Chunk 03: A schedule primitive and a host trigger

- **Description:** Ruling on discodon#2876, option A. Requirements: Discodon's `requirements-scheduled-evals.md`
  (copy: scratchpad/d-schedule/), Q1–Q7 ruled by the owner 2026-11-29 ("yes to all recommendations",
  `owner-rulings.md`): one versioned schedule declaration, due state in the store, one tick entry point; day caps at
  admission; self-suspend after N non-completing runs; a failure port beside the regression sink; a spend mode on
  every launch and run; run-now as an apparatus launch. Built inside 3tears-evals.
- **Depends on:** none (the requirements doc arrived 2026-11-29)
- **Deliverables:** per the requirements doc
- **Tests:** per the requirements doc
- **Acceptance criteria:** per the requirements doc
- **Type:** cumulative-final
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Stats certificate re-certified on the final tree
  3. Committed, then `/prawduct:critic cumulative` run and blocking findings resolved
