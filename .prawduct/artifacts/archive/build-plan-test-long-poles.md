---
artifact: build-plan
version: 1
scope: test-long-poles
branch: chore/test-speed-develop
base: develop
working-branches: []
last_validated: 2026-12-15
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
lifecycle: superseded
archived: 2026-12-15
superseded_by: "build-plan-test-speed.md: chunk 01 (the enforcement scans) and the worker-process declines fold into the test-speed PR; chunk 02 (the copy follower) landed on the evals line, where that code lives (owner ruling 2026-12-15, #1461's two parts)"
unbuilt_at_archive: no review certifies 2 of 2 chunks (Chunk 01, Chunk 02) — the scope shipped; whether they were built is not recorded
maintained: false
---

> **Archived — no longer maintained.** This plan records what was built, not what will be. Do not edit it to reflect later changes; write those where they are true.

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
  found no hot spot: the cost is spread over about ten whole-workspace passes of the no-whole-reads walker. Three
  candidate changes gave identical output and identical CPU, so they were reverted. Halving them means restructuring
  the walker; filed as #1460.
- **Chunk 01 shortfall, accepted:** the public-API and private-binding scan tests fell about 25-45%, not by half
  (48 to 25.8-36.1 s; 43 to 24.4-37.4 s, pool runs 013916d6, 08901d63, 365c41b4 on the evals-line tree). What remains
  is mostly parsing every file, which a cold pool workspace cannot skip. Recorded as missed, not met.
- **Unstacked onto develop** (owner ruling 2026-12-15, in `.prawduct/owner-rulings.md` on `chore/test-speed`,
  "test speed: fold the cacheability PRs; unstack #1461"): #1461 no longer waits on #1447. This branch,
  `perf/test-long-poles-develop`, is cut from develop and carries only what develop's code takes:
  - the private-binding and public-API scan speed-ups (chunk 01);
  - the worker processes declined as uncacheable (#1463), less `SharedArrowPool._started_generation`, which develop
    does not have.
  Not carried: the dict-state walk speed-up (#1545 makes that walk cheap on develop, so `dict_state_detection/` is
  untouched here and no exported signature grows); chunk 02 and chunk 03 (the copy follower's held-files take and its
  100,000-key and held-cap tests come from main's v0.96.6/7 line, which develop does not have; they ride #1447).

**Level:** Medium: enforcement-walker changes in one package and `.testament.toml` declines; no API change.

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

**Where it landed:** on the evals line only (2026-12-15, owner ruling "#1461's two parts"): develop has no held-files
take or held-cap tests until the evals merge brings them. Measured on the pool there, two runs each: the slowest test of
`test_copy_follower_reset_from_volume.py` took 29-31 s (from 265 s) and of `test_copy_follower_delta_files.py`
16-19 s (from 199 s).

## Review

Critic mode: cumulative-final (one review over both chunks at the boundary).
