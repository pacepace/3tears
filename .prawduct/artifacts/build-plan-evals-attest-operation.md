---
artifact: build-plan
version: 2
scope: evals-attest-operation
branch: evals/batch-8
base: evals/main
working-branches: []
last_validated: 2026-11-30
depends_on:
  - artifact: security-model
governed_by:
  - artifact: project-preferences
    dispositions:
      - "a failure reaches the caller or is recorded → conforms: a refused operation is a 403 naming it, nothing written"
      - "lockstep family versions → conforms: no version bump"
partition: "one Opus delegate built chunk 01, one Opus delegate each chunks 02 and 03, one Sonnet delegate started 04; the main session finishes 04, integrates, gates and lands"
---

# Build plan: a host vouches a person per operation

## Goals

**Response taken:** Proceed. Owner, 2026-11-30: gate person-tier writes to the owner's own web session "only for the
label queue" (`owner-rulings.md`); a host needs the operation to vouch differently per operation. Velocity ruling in
force: the breaking change to `EvalHost.attests_person` is allowed (one production host, told).

**Decisions made mid-build:**
- `operation` is a required keyword: a compatible fallback would vouch every operation alike, which defeats the ruling.
- A label-queue rating of a blind-read item is attested as `label_queue_rate`, not `blind_read_answer`, closing a route
  around a host that refuses queue labels.

- Discodon skips .7; its release .8 carries all four chunks, so one cumulative review covers them.
- The thresholds builder died before committing. The main session finishes its diff rather than restarting it. A rule on
  a watch that 17.12 did not state is refused where a schedule is written, never where a stored one is read.

- `ScheduleWatch.thresholds` names FURTHER measures, disjoint from `measures`, and carries no default from the watch's
  pair (review, 2026-11-30). As entries of `measures` overriding the pair, a 17.12 ticker would have checked them at the
  pair, so the additivity sentence was false and the change a major. Disjoint, the pair's meaning never moves; the cost,
  disclosed in the ledger and the guide, is that a 17.12 ticker does not check them.

- The disjoint rule, and a figure below 0, are refused in `schedule_create` and `schedule_update`, never by the model: a
  17.12 edit or a `model_copy` can store either shape, and one unreadable schedule leaves its whole scope unticked
  (review, 2026-11-30). A stored overlap is checked at the pair, as 17.12 checks it. Held by a matrix over `.6`'s own
  code: old and new writers, old and new readers.

## Build Chunks

### Chunk 01: The person check is asked per operation

- **Description:** `attests_person(*, scope_id, caller, person, operation)`; each person-tier operation passes its own
  action name, defined once beside its action.
- **Depends on:** none
- **Deliverables:** the signature, six callers, the guide and the migration note
- **Tests:** a host refusing one operation and allowing another; each caller's own name
- **Acceptance criteria:** a host can vouch `label_queue_rate` only for an owner's session and relay the rest
- **Type:** code
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed, then `/prawduct:critic cumulative` run and blocking findings resolved

### Chunk 02: A seed corpus case set lists a template's own cases, by name

- **Depends on:** 01
- **Acceptance criteria:** a corpus `{"name","template","template_cases"}` is minted, re-minted by a definitions reset,
  and seen by definitions drift
- **Type:** code
- **Done when:** merged with its tests passing

### Chunk 03: Discodon's exports, and a recording launcher for a host's tests

- **Depends on:** 01
- **Acceptance criteria:** the label queue, RegressionAlert, ScheduleTick and RegressionFlag are public; a host's test
  ticks a schedule without launching
- **Type:** code
- **Done when:** merged with its tests passing

### Chunk 04: A schedule's watch states each measure's own thresholds

- **Depends on:** 02, 03
- **Acceptance criteria:** additive `ScheduleWatch.thresholds`, disjoint from `measures`, at durable 17.13; each
  measure is checked at its own figures; a 17.12 schedule, one naming a measure twice included, still reads
- **Type:** cumulative-final
- **Done when:**
  1. Merged, generated files regenerated, certified, suite green
  2. Committed, then `/prawduct:critic cumulative` run and blocking findings resolved
