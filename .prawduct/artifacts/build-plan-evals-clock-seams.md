---
artifact: build-plan
version: 2
scope: evals-clock-seams
branch: fix/evals-clock-seams
base: evals/main
working-branches: []
last_validated: 2026-11-29
depends_on:
  - artifact: api-contract
governed_by:
  - artifact: project-preferences
    dispositions:
      - "leading underscores are a stability contract (no public API only for a test) → conforms: Clock/IdSource and the new constructor parameters are front doors a host can pass, defaulting to today's behaviour"
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: a clock with no zone is refused"
      - "test fakes declare parity → conforms"
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump (work PRs never bump)"
      - "delegation and delegate verification (owner 2026-11-22) → conforms: see partition"
      - "inner-loop verification on testament (owner 2026-11-22) → conforms"
partition: "one delegate (Opus) built chunk 01 in an isolated worktree; the main session integrated it, added chunk 02 itself (one test), and runs the evals suite on the pool"
---

# Build plan: evals clock and id seams

## Goals

**Response taken:** Proceed. The owner, 2026-11-29: "Don't file just fix, using subagents", then "Optimize but not to
the point of pain or risk" (`owner-rulings.md`). The evals half of the test seams Hearsay reported; the other three
ride `fix/test-seams` (`build-plan-test-seams.md` there). Evals work lands on the evals line, not in its own PR: this
branch merges into `evals/main`, which #1163 carries to develop.

**Product:** A host builds the engine's objects (storage, leases, the sqlite store, a launch group, the launch host,
the job manager) with a clock and an id source of its own, so a test that supplies them reads no wall clock and
draws nothing it did not supply. Every default keeps today's behaviour.

**Out of scope (owner: optimize, not to the point of pain or risk):** the runner's per-cell ids and cell-order
shuffle, the launch job's `created_at`, `EvalResult`/trace defaults, the 24 `default_factory` fields, `utc_now_iso`,
`schema/subject.py` `_now_iso`, the contended-renewal jitter, and a quick-path parameter. They sit inside the runner
and the ops layer; threading sources there costs far more change than the cacheability it buys.

**Decisions made mid-build:**
- One `Clock`/`IdSource` definition for the package (`schema/stamps.py`); the id source returns a UUID so each
  caller formats it (document id string, etag hex).
- A store that keeps its own clock still wins over a supplied one for lease time, so every process reads one clock.
- `LaunchHost` takes the clock from its storage (one clock handed in once) and an `ids` field.
- Chunk 04, #1793: Discodon preferred a package op deleting an analysis with its insights under one confirm; exporting the rule removes the duplicate copy at a fraction of the surface change, so that op is not built here (owner: optimize, not to the point of pain).
- Chunk 03 (added mid-build, 2026-11-29): Discodon measured a cause for #1317 in ops/lenses.py, which is in the stats certificate's closure; taken here so the branch certifies once rather than twice. Discodon's #3441 screen waits on it: tell Discodon the rev when it lands.
- Chunk 02 (added mid-build): a flake surfaced on the boundary run of `fix/test-seams`; it is an evals test, so it
  is fixed here.

**Level:** Medium: public constructor parameters across the engine.

## Build Chunks

### Chunk 01: The engine's front doors take a clock and an id source

- **Description:** `EvalStorage(clock=)`, `JobLeases(ids=)`, `SqliteDocumentStore(ids=)`, `LaunchGroup(clock=, ids=)`,
  `LaunchHost(ids=)`, `EvalJobManager(clock=)`, threaded to the inner reads they own.
- **Depends on:** none
- **Deliverables:** the parameters, `packages/evals/src/threetears/evals/schema/stamps.py`, the regenerated API surface files
- **Tests:** per front door, a supplied source is what the stored rows carry; the default still stamps now and mints
  fresh uuid7s
- **Acceptance criteria:** storage, lease and launch-group tests that supply their sources are cacheable on the pool
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed

### Chunk 02: The two-take-ups race test tests the race it names

- **Description:** `test_of_two_take_ups_racing_exactly_one_wins` asserted the loser always meets `ConflictError`,
  which holds only when both take-ups read before either writes. Under pool load one can finish before the other
  reads, and the late one is refused as a live run, a different rule. The test now holds both reads until both
  have read, so it always exercises the race.
- **Depends on:** none
- **Deliverables:** the test, forcing the interleaving with a thread barrier on the run read
- **Tests:** the test itself
- **Acceptance criteria:** the test passes, and fails if the store let both writes land
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed

### Chunk 04: `is_pass` and `require_delete_confirmation` public; the host's declarable axes named

- **Description:** Discodon's persona cell (#2316) needs `is_pass` from a public path; its campaign form (#2673) needs the axes a host's campaign may declare (`refuse_as_axis` decides them). Both in the certificate's closure, so they land before the one certification.
- **Depends on:** none
- **Deliverables:** `is_pass` exported like its siblings (tier host-contract, since the host guide teaches it); the existing read `threetears.evals.analysis.declarable_axes(profile)` (with `DeclarableAxes`, `OpenAxisFamily`) promoted to host-contract, since Discodon's campaign form adopts it and the host guide teaches it; `require_delete_confirmation` exported from `threetears.evals.run` (tier host-contract) for Discodon's #1793, which composes a delete from catalogue actions. Both names had left the roots in the 2026-11-17 sweep for having no host consumer; they have one now
- **Tests:** the read agrees with `refuse_as_axis` on every name it lists
- **Acceptance criteria:** a host reaches both through public paths
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed

### Chunk 03: Launch pricing reads a sibling's cost once, not per run per arm (#1317)

- **Description:** On the sibling-template fallback, `borrowed()` (ops/lenses.py) hydrated up to 200 results per
  unmatched sibling run looking for a cost before computing differences that need only the run, and `price()`
  re-listed the scope's runs per arm: linear at ~53 ms per sibling run (Discodon's measurement, pacepace/discodon#3470).
  Compute differences first, price only a run that would beat the closest, count costs grouped by run, list the
  scope's runs once per quote.
- **Depends on:** none
- **Deliverables:** the read path in ops/lenses.py (and any storage read it needs, on every backend)
- **Tests:** a counting-store test: 5 and 50 unpriced siblings give the same read count and the same disclosure;
  every existing pricing test unchanged
- **Acceptance criteria:** the quote's output (price or refusal, and disclosure) is unchanged for every input; reads
  no longer grow with the sibling count
- **Type:** cumulative-final
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Stats certificate re-certified on the final tree and committed
  3. Committed, then `/prawduct:critic cumulative` run and blocking findings resolved
