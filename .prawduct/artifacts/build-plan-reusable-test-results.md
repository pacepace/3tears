---
artifact: build-plan
version: 1
scope: reusable-test-results
branch: chore/reusable-test-results
last_validated: 2026-12-27
---

# Build plan: the pool can reuse more of the unit suite's results

## Goals

Issue #1705, steps 2, 4 and 5. The owner's goal is a test pool that reruns only what a change could have broken. Today 47% of
the unit suite's results can be reused; testament estimates 88% with steps 4 to 6.

- **Cut from develop, not the release branch**, so the pull request shows its own files alone. It is checked merged with
  `release/0.102.0` too, where the loop guard judges the pool's unit suite.
- **Every changed test passes on both clocks**, the pool's pinned one and the real one (`docs/testing.md`, "The pinned
  clock"). The constant #1705 gives for three files holds on both in two of them; `test_gone_markers_by_copy.py` commits
  in a real transaction, which refuses an old epoch, so it draws its own inside each test.
- **Tests only.** No file under `src/` changes, and no assertion changes.
- **Not here:** step 1 (merges, the maintainer's), step 3 (a census of develop, after those merges) and step 6 (the shared
  Arrow store's piece server, whose design is item (c) of #1409).
- **Left out on purpose:** the unpushed commit 1600cfa2c, which imports trafilatura only when a page is read. Testament does
  not list that import as a cause, and with it the root warm-up, which runs only where trafilatura is already imported, would
  be skipped and its cost would fall in a test's loop turn.

## Chunks

### Chunk 01: no clock read outside a test, and a test's database off the loop

- **Files:** `conftest.py`, `packages/search/tests/conftest.py`, the three `packages/core/tests/unit/backends/` files that
  made an epoch at import, `packages/agent/acl/tests/unit/test_reads_past_the_rail_cap.py`.
- **Acceptance:** the warm-ups read no clock and still pay the first read's cost; the three files read no clock at import;
  the longest loop turn of `TestTheVisibleSet` is far under the guard's 250 ms; the unit and integration suites pass, on this
  branch and, for the changed files, merged with `release/0.102.0`.
- **Critic mode:** cumulative
