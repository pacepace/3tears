---
artifact: build-plan
version: 1
scope: test-long-poles
branch: perf/test-long-poles
base: develop
working-branches: []
last_validated: 2026-12-09
depends_on:
  - artifact: project-preferences
governed_by:
  - artifact: project-preferences
    dispositions:
      - "tests are contracts (AGENTS.md) → conforms: no assertion, input, case or tolerance is dropped; a test is made cheaper or cut into pieces the pool can spread, never made to prove less"
      - "leading underscores are a stability contract → conforms: no public API for a test's sake"
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms"
      - "delegation and delegate verification (owner 2026-11-22) → conforms: see partition"
      - "inner-loop verification on testament (owner 2026-11-22) → conforms"
      - "no agent attribution (CLAUDE.md) → conforms"
partition: "delegated, 2 delegates in isolated worktrees on Opus (01 enforcement, 02 core copy follower), main session integrates on perf/test-long-poles and runs the heavy run on the pool; the evals long poles ride the evals line (build-plan-evals-test-long-poles.md on perf/evals-test-long-poles off evals/main), 3 more delegates, also integrated by the main session"
---

# Build plan: test long poles (core and enforcement)

## Goals

**Response taken:** Proceed. The owner, 2026-12-09: "Please knock down as many long poles as you can so we get the
total test duration much shorter when distributed to 50+ runners".

**Why it matters:** the testament pool splits the `default` suite by file (no `--dist loadgroup`, so no groups) into
hundreds of batches. With 50+ runners the run ends when its slowest single test ends, not when the suite's total
work is done. Measured on the pool (testament `tests slowest`, 2026-12-07..09, medians on loaded runners): an
enforcement-only run of 14,322 tests (request 08c2bb77) took 298 s, 255 s of it one batch holding one test.

**Product:** every test named below runs in well under a minute on the pool, ideally under 20 s, and proves exactly
what it proves today.

**Levers, in order of preference:**
1. make the code under test cheaper where it is slow for everyone (a product speed-up is the best outcome);
2. stop recomputing: a whole-workspace scan goes through the on-disk enforcement scan cache
   (`threetears.enforcement.common.scan_cache`: `file_facts` per file, `ScanCache.memoised` for a whole scan), as
   about fifteen gates already do;
3. cut a monolithic test into independent pieces (parametrize by package or source root) so the pool spreads them,
   when the pieces do not each repeat the same expensive setup;
4. make the test's own setup cheaper (smaller fixture that still reaches every branch the assertion needs).

**Never:** fewer cases, fewer files walked, looser tolerances, a skip, a new marker that moves a test out of the
`default` suite, a raised timeout, or an assertion removed.

**Out of scope:** the evals long poles (their own plan on the evals line); tests on other people's branches
(`test_shared_arrow_worker_heap.py`, not on develop).

**Decisions made mid-build:**
- Owner, 2026-12-09: "for the ones targeting core develop, please go ahead and open a PR but do not merge it, wait for
  maintainer. Write a good description with evidence of the test improvements delivered. advise on whether it's a
  minor or fix release." So this branch gets a PR into develop once integrated, reviewed and green; the description
  carries before/after pool timings per test with run ids; the release advice (minor if any public API grows, per
  `test_api_growth_requires_a_minor_bump.py`, else a fix release) goes in the PR and to the owner. The evals branch is
  not part of this ask.
- **Descoped from chunk 01: `test_no_whole_reads` and `test_use_the_helper` (about 80 s each), unchanged.** Profiling
  (py-spy, whole run) found no hot spot: the cost is spread over about ten whole-workspace passes of the 10k-line
  no-whole-reads walker (parse ~14%, schema collection ~12%, module visitor ~22%, parameter flow ~10%). Three candidate
  changes (lazy CTE lookup, skipping context markers in the visitor, an iterative scope walk) gave identical output and
  identical CPU (76.2 s against 76.3 s), so they were reverted. Memoising the analysis through the scan cache would not
  shorten a pool run: the two tests run in separate batches at the same time, each from a cold cache. Halving them
  means restructuring the walker, which is its own piece of work; filed as a backlog follow-up. They are now the
  enforcement area's long poles.
- Chunk 02's tests are not on develop: they came from main's v0.96.6/7 line, which PR #1447
  (`merge/main-0966-into-develop`) brings back. This branch merges #1447's head under itself, so its PR is stacked on
  #1447 and lands after it.
- Three exported dict-state functions (`find_dict_state_violations`, `find_mutated_state_violations`,
  `without_call_scoped`) gain optional keyword-only parameters (`modules=`, `scoped=`) so the runner can share one parse
  and one call-scope decision across its walks. Kept public rather than routed through private helpers: the runner is
  another module, and the underscore contract forbids it binding another module's private names. Backward compatible,
  but it is exported-signature growth, so the release advice is a minor.
- **Chunk 01 shortfall, accepted:** the public-API and private-binding scan tests fell about 25-45%, not by half
  (48 to 25.8-36.1 s; 43 to 24.4-37.4 s). What remains is mostly parsing every file, which a cold pool workspace cannot
  skip; neither is the area's long pole now (the no-whole-reads pair at ~80 s is). Recorded as missed, not met; the
  next speed-up of these scans rides #1460's walker work.

**Level:** Medium: test and enforcement-walker changes across two packages, plus one copy-follower change (keys made off the event loop); the exported dict-state signatures grow (see above).

## Results (pool)

Times are seconds on the testament pool; runners differ about 3x in speed, so each "after" names its run.

| Test | Before | After |
|---|---|---|
| enforcement `test_dict_state_detection.py::…::test_no_unexplained_raw_dict_state` | median ~199 (248 alone, request 08c2bb77) | 25.5 (run 013916d6), 30.8 (run 0dcb10ba) |
| enforcement `test_public_api_has_a_caller.py::…::test_the_scan_covers_the_workspace` | median ~48 | 36.1 (run 013916d6), 25.8 (run 08901d63) |
| enforcement `test_private_binding.py::…::test_the_scan_covers_the_workspace` | median ~43 | 37.4 (run 013916d6), 24.4 (run 365c41b4) |
| enforcement `test_no_whole_reads` / `test_use_the_helper` | ~77 / ~77 | unchanged (descoped above) |
| core `test_copy_follower_reset_from_volume.py::test_files_held_past_the_full_…` | 274.5 (run 4bbb638f) | 29.8 / 27.6 / 31.1 (runs ce1661da, f0e8b805) |
| core `test_copy_follower_reset_from_volume.py::test_the_held_cap_counts_only_…` | 338.1 (run 4bbb638f) | 26.8 / 24.7 / 27.1 |
| core `test_copy_follower_delta_files.py::test_a_write_holding_every_state_…` | 281.9 (run 4bbb638f) | 35.0 / 17.8 |
| core `test_copy_follower_delta_files.py::test_the_held_cap_trips_…` | 48.5 (run 4bbb638f) | 11.4 / 14.9 |

Flakes seen. Fixed here: `test_the_held_cap_counts_only_…` failed 12 of 21 runs on 2026-12-09 on the loop-stall
guard. Its stall was the test's own end freeing its fake change log's 1.1-1.6M decoded records inside the last loop turn
(neither `gc.freeze()` nor a disabled collector removed it); a synchronous fixture now holds each world until teardown,
so they are freed off the loop (pool runs fe7ad5bd, 6d3cc134, 6b293440, c3cb743b: 115 of 115). Left for #1460:
`test_another_tables_change_applies_while_a_reset_table_stages_its_full` missed its 2.0 s wall-clock bound once (a
worker process starts inside the timed call).

## Build Chunks

### Chunk 01: enforcement gates

Pool medians (loaded runners): `tests/enforcement/test_dict_state_detection.py::TestDictStateDetection::test_no_unexplained_raw_dict_state`
199 s (248 s alone in a batch); `test_no_whole_reads.py::test_no_whole_reads` 77 s and `test_use_the_helper.py::test_use_the_helper`
77 s (both run the same `no_whole_reads` analysis, each in its own batch); `test_public_api_has_a_caller.py::…::test_the_scan_covers_the_workspace`
48 s; `test_private_binding.py::…::test_the_scan_covers_the_workspace` 43 s.

**Acceptance:** each named test's time on the pool falls by at least half, measured before and after on the pool;
each gate still fails on the input that must trip it (its own unit tests in `packages/enforcement/tests` stay green).

### Chunk 02: core copy-follower tests

Pool medians: `packages/core/tests/unit/collections/test_copy_follower_reset_from_volume.py::test_files_held_past_the_full_are_read_a_pass_bound_at_a_time_in_epoch_order_each_once`
265 s; `…::test_the_held_cap_counts_only_keys_heard_after_a_wait_began_never_the_backlog_before_it` 241 s;
`test_copy_follower_delta_files.py::test_a_write_holding_every_state_keeps_the_changes_heard_in_their_files_and_no_key_in_memory`
199 s; `…::test_the_held_cap_trips_on_keys_heard_in_a_wait_and_never_on_the_backlog_held_by_file_name` 63 s.

**Acceptance:** as chunk 01: at least half off each, measured on the pool, same proof.

### Chunk 03: the held-cap tests to scale, and their stall fix shown on busy runners (#1463)

#1463 (filed 2026-12-09 by the testament session) reports the held-cap test at 150–460 s, uncacheable (`socket`, the
copy's worker process) and failing 9 of about 20 runs on the loop-stall guard. Every failure it cites is on
`plans/page-bytes-carried` (abb0725c4, 7cac29253), a tree without chunk 02: there the test still takes `(_volume:
Path)`, and the loop thread was held by `Task.task_wakeup()` as the test ended (the fake log's records freed in the last
turn, chunk 02's fix); the `shared_arrow._remove_parts`/`sweep` frames in those dumps are another thread's. On this
branch the test already runs ~25 s on monad-1, with one pass recorded on the fixed tree.

What is left: 25 s is still a pole (default's p99 is 3.5 s), and the fix has one run's evidence.

**Acceptance:** the held-cap counting test and its trip sibling (and the delta-files held-cap test, if it shares the
shape) prove the same property at a scale set by patching `HELD_WHILE_WAITING_CAP` down, as the file's other cap tests
do: the backlog still past the cap and spanning more than one pass, the keys heard during the wait under it (over it
for the trip test). Shown by mutation: counting the backlog toward the cap makes the counting test fail. Each falls
to a few seconds on the pool; ten or more pool runs of each are green, busy runners included. Tests that reach the
copy's worker process are declared uncacheable by one `site` entry in `.testament.toml` (owner ruling 2026-12-09:
"mark tests uncacheable to avoid the noise"; a forkserver child is never cacheable), and the held-cap tests read
`declared` on the pool, or the other cause they still have is named.

## Review

Critic mode: cumulative-final (one review over both chunks at the boundary).
