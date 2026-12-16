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

**Fix:** a first page that holds several states is followed by one page sized to the broker's reply cap: a small
table ends in it and is read whole; one that outlasts it is cut into `streams` x 8 parts as before. A first page
inside one state is cut past it as before. **Decisions made mid-build:** the first design estimated rows from the
first page; the paired native review of rev-20261216T131849Z-2bf952fd showed the page (999 rows) bounds any estimate,
so it could not tell a small table from a big one with small first states. Replaced by the reply-sized second page.

**Not in scope, recorded:** brooks-nuc (4 CPUs) cannot show 2.0x at six streams even before cfa862b4b (1.12-1.54x).
Owner ruling 2026-12-16: speed-ratio tests stop running there (by routing, never a looser bound), and this fix is
backported to release/0.96.x once a brooks-nas or markpace-mbp run shows the 2.0x and the Critic has cleared it.

**Level:** High on the cause (bisected from history, reproduced by a pool probe). The 2.0x on brooks-nas or
markpace-mbp is still to be shown on the fix: the pool has routed every timing run since to brooks-nuc.

## Build Chunks

### Chunk 01: a table whose first page holds several states is read on to one reply-sized page

- **Description:** `_probed_beside` reads on to a reply-sized second page when the first holds several states
  (`_one_state`), in `packages/core/src/threetears/core/collections/delta_fold.py`; CHANGELOG.
- **Tests:** `packages/core/tests/unit/collections/test_delta_fold_rebuild_schedule.py` (a capped fake L3 that sizes
  later pages to its reply cap): a small table is read in at most two files (old code: 18); a skewed one and a big one
  are still cut into many; the existing schedule test unchanged. Speed: `test_delta_fold_rebuild_streams_live.py`
  (integration_timing).
- **Type:** cumulative-final
- **Done when:** the unit proof and collections units pass, lint and typecheck clean, `/prawduct:critic cumulative`
  run and blocking findings resolved.
