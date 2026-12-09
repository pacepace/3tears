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

**Level:** Medium: test and enforcement-walker changes across two packages, no API change intended.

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

## Review

Critic mode: cumulative-final (one review over both chunks at the boundary).
