---
artifact: build-plan
version: 2
scope: rebuild-part-size-1555
branch: fix/rebuild-part-size
base: evals/main
working-branches: []
last_validated: 2026-12-16
partition: "serial, because it is one chunk in one module, built in the coordinating session's worktree .claude/wt/rebuild-part-size, cut at origin/evals/main 88811656e"
---

# Build plan: a rebuild cuts a small table into as few parts as its rows warrant (#1555)

## Goals

**Response taken:** Proceed, citing #1555 and the owner's ruling of 2026-12-16 (".26 tagged past the two filed
integration-timing reds; both investigated and fixed").

**Problem:** `test_rebuild_streams_speed_at_real_size` has failed on every runner since cfa862b4b (2026-12-07, shipped
in main v0.96.6, on evals/main; develop gets it through #1447). On brooks-nas and markpace-mbp it read 1.0-1.2x against
the 2.0x it passed at before. Testament's history splits cleanly: every run of a commit with cfa862b4b fails, and none
without it fails on those two runners. That commit cuts every state-led table into `streams` x 8 parts past its first
page whatever its size, so a 20,000-row table is read in 49 reads of ~400 rows. A pool probe on brooks-nuc measured
0.72-0.81x in 833 reads at 8 parts a stream, against 1.16-1.37x in 119 reads at one.

**Fix:** the first page estimates the table's rows (the whole states it holds, their rows a state, times the states
left). The rest is cut into parts of at least 50,000 rows, at least one a stream (later states may be big), and at
most `streams` x 8. A first page inside one state is a big table, cut as before.

**Not in scope, recorded:** brooks-nuc (4 CPUs) cannot show 2.0x at six streams even before cfa862b4b (1.12-1.54x).
Whether ratio tests run there is a routing decision (`.testament.toml`, or #1498) for the owner, not this code.
Backporting to release/0.96.x (production) is the owner's call too.

**Level:** High on the cause (bisected from history, reproduced by a pool probe). The 2.0x on brooks-nas or
markpace-mbp is still to be shown on the fix: the pool has routed every timing run since to brooks-nuc.

## Build Chunks

### Chunk 01: the parts past a table's first page sized by the rows it estimates

- **Description:** `_parts_for`, `_PART_ROWS_AT_LEAST`, `_ReadStep.per_state`, `_probed_beside` returning the
  estimate, in `packages/core/src/threetears/core/collections/delta_fold.py`; CHANGELOG.
- **Tests:** `packages/core/tests/unit/collections/test_delta_fold_rebuild_schedule.py`: a table of few rows a state
  and a skewed one are each read in its first page and one part a stream (old code: 18 files); a big table is still cut
  into many; the existing schedule test unchanged. Speed: `test_delta_fold_rebuild_streams_live.py`
  (integration_timing).
- **Type:** cumulative-final
- **Done when:** the unit proof and collections units pass, lint and typecheck clean, `/prawduct:critic cumulative`
  run and blocking findings resolved.
