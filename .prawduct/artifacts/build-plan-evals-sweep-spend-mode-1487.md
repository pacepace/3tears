---
artifact: build-plan
version: 2
scope: evals-sweep-spend-mode-1487
branch: evals/sweep-spend-mode-1487
base: evals/main
working-branches: []
last_validated: 2026-12-13
partition: serial, because it is one small change
---

## Goals

**Response taken:** Owner ruling 2026-12-13 (evals/main 4fff750e4), issue #1487.

**Product:** `SweepSettings` gains `spend_mode`, passed to every arm's launch and refusing `monitoring` as `run_launch` does.

**Architecture:** One field on the sweep's shared settings, mirrored on its record (`SweepLaunchArguments`, core minor 15.31) so a take-up launches an arm under it; one shared refusal function used by both launches. Default `apparatus` keeps every existing caller unchanged.

**Constraints:** evals line only (packages/evals and the root CHANGELOG); no version bump.

**Level:** High.

## Scaffolding

### Verification Strategy

Named test files on the pool: the sweep launch and resume tests, the core schema pins, the API surface snapshot, the two enforcement tests; lint and typecheck.

## Build Chunks

### Chunk 01: sweep spend_mode

- **Description:** Add the field, stamp it on every arm (interleaved group included), refuse monitoring up front, record it, bump the core minor.
- **Depends on:** none
- **Deliverables:** `SweepSettings.spend_mode`, `SweepLaunchArguments.spend_mode`, core minor 15.31 with ledger, pins, MIGRATIONS and CHANGELOG entries, regenerated snapshots, tests
- **Tests:** a decision sweep records decision on every arm under both schedules and on its record; monitoring is refused before anything is created; omitted stays apparatus
- **Acceptance criteria:** the named tests pass
- **Type:** cumulative-final
- **Done when:**
  1. Acceptance criteria met
  2. Committed as `feat(evals-sweep-spend-mode-1487): a sweep takes a spend mode (Chunk 01)`
