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

**Superseded 2026-12-21.** develop's v0.100.0 sizes a rebuild's parts by rows, and evals/main takes that code with its
merge of v0.100.1; the fix this plan built is dropped (`.prawduct/owner-rulings.md`, #1555 leaves the evals line).

## Goals

**Response taken:** Proceed, citing #1555 and the owner's ruling of 2026-12-16 (".26 tagged past the two filed
integration-timing reds; both investigated and fixed").

**Problem:** `test_rebuild_streams_speed_at_real_size` has failed on every runner since cfa862b4b (2026-12-07, shipped
in main v0.96.6, on evals/main; develop gets it through #1447). On brooks-nas and markpace-mbp it read 1.0-1.2x against
the 2.0x it passed at before. Testament's history splits cleanly: every run of a commit with cfa862b4b fails, and none
without it fails on those two runners. That commit cuts every state-led table into `streams` x 8 parts past its first
page whatever its size, so a 20,000-row table is read in 49 reads of ~400 rows. A pool probe on brooks-nuc measured
0.72-0.81x in 833 reads at 8 parts a stream, against 1.16-1.37x in 119 reads at one.

**Fix:** a table whose first page holds several states is read on by one stream until it ends or 50 pages' rows (about
50,000) or 32 MiB are read, or one state has given 4 pages' rows: a small table is read whole; one that goes on is cut into `streams` x 8 parts as before. A
full first page inside one state is cut past it as before. **Decisions made mid-build:** the first design estimated rows from the
first page; the paired native review of rev-20261216T131849Z-2bf952fd showed the page (999 rows) bounds any estimate,
so it could not tell a small table from a big one with small first states. Replaced by one reply-sized second page, which the native review of rev-20261216T151540Z-3068d7e7 showed is
reply-sized only on an unversioned PostgreSQL table behind a capped broker: on YugabyteDB, a versioned table or an
uncapped L3 a small table was still cut into about 46 parts. Replaced by the one rule on rows read (with a byte bound,
so wide rows never put hundreds of megabytes on one stream), which needs to know neither the L3 nor the page. A native
review of 26957a42e then showed that counting the table's rows alone lets one stream read on through a big state for 50
pages, where the first page looked short (a versioned page's gone keys) or lay in a small state. **The definition the
earlier forms lacked:** a table is big when the rows read say so, or when one of its states does: the state the read is
in has given 4 pages' rows. The review of 7dc6daedd added one bound, 100 pages whatever they keep (a versioned table's
gone keys), and one accepted cost: the read passes its limit by at most one page, which a broker that names its reply cap
sizes to a reply, in one statement.

**Not in scope, recorded:** brooks-nuc (4 CPUs) cannot show 2.0x at six streams even before cfa862b4b (1.12-1.54x).
Owner ruling 2026-12-16: speed-ratio tests stop running there (by routing, never a looser bound), and this fix is
backported to release/0.96.x once a brooks-nas or markpace-mbp run shows the 2.0x and the Critic has cleared it.

**Level:** High on the cause (bisected from history, reproduced by a pool probe). The 2.0x on brooks-nas or
markpace-mbp is still to be shown on the fix: the pool has routed every timing run since to brooks-nuc.

## Build Chunks

### Chunk 01: a table whose first page holds several states is read on until it ends or is no longer small

- **Description:** `_probed_beside` reads on, when the first page holds several states (`_one_state`), until the table
  ends or `_PROBED_PAGES` pages' rows or `_PROBED_BYTES` are written, in `packages/core/src/threetears/core/collections/delta_fold.py`; CHANGELOG.
- **Tests:** `packages/core/tests/unit/collections/test_delta_fold_rebuild_schedule.py` (three fake L3s:
  one naming a reply cap, one naming none, a hashed lead): a small table is read into one file (38-49 before); a skewed
  one and a big one are still cut into many, and so is a small one of wide rows; the existing schedule test unchanged.
  `test_delta_fold.py`'s streams test found its split by an `ANY` that only the over-cut of its 240-row table issued on
  a hashed lead; it now finds it by the statement each part issues, and is red on a rebuild that never splits. Speed: `test_delta_fold_rebuild_streams_live.py`
  (integration_timing).
- **Type:** cumulative-final
- **Done when:** the unit proof and collections units pass, lint and typecheck clean, `/prawduct:critic cumulative`
  run and blocking findings resolved.
