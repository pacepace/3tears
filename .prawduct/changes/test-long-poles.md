---
schema: 1
type: perf
scope: test-long-poles
date: 2026-12-09
title: The slowest core and enforcement tests run in a fraction of their time, proving the same things
---
On the testament pool a run ends when its slowest single test ends, so the tests that ran for minutes set every run's
wall clock. This scope cuts them without proving less (plan `.prawduct/artifacts/build-plan-test-long-poles.md`).

### Chunk 01: enforcement gates
The dict-state walk parses the workspace once and decides call scope once per root set, without walking a module for
each name it asks about (about 200 s to about 25-31 s on the pool). The private-binding scan reads a file's patch names
and own objects in one walk; the public-API scan spells a statement only to refuse it and walks each function once.
Each scan's output over the workspace is identical to before. `test_no_whole_reads` and `test_use_the_helper` (about
80 s each) are unchanged and filed as pacepace/3tears#1460.

### Chunk 02: core copy follower
A take makes the keys its records list (and an older writer's record that names no file) into Arrow off the event loop,
where it had made up to a million keys in one loop turn. The copy follower's 100,000-key tests page as the copy does by
default, not at the small tests' 50 keys a page (274-338 s to about 18-35 s). The held-cap test's loop stall, its own
fake log freed inside the last loop turn, is fixed by holding each test's world until teardown.

### Chunk 03: the held-cap tests to scale (#1463)
The three held-cap tests run at a twentieth of the copy's cap and pass bound (`HELD_WHILE_WAITING_CAP` and
`PASS_STAGE_KEYS` patched down, commits of 5,000 keys, still past `INLINE_KEYS` so the worker path is the same): every
ratio they prove is kept, and counting the backlog toward the cap still fails them (pool medians 22.7 s to 2.0 s,
10.1 s to 0.7 s, 3.1 s to 2.6 s; 12 runs each, all passed). The copy's worker processes are declined as uncacheable in
`.testament.toml` (owner ruling 2026-12-09): a forkserver child is never cacheable. What still keeps these tests from
the cache is `cpu_quota`'s read of `/sys/fs/cgroup/cpu.max`, a cause of its own.

## Consumer note
`threetears.enforcement.dict_state_detection`'s `find_dict_state_violations`, `find_mutated_state_violations` and
`without_call_scoped` take optional keyword-only `modules=` and `scoped=` arguments, so a caller running several walks
can share one parse and one call-scope decision; existing calls behave as before. The copy follower's take no longer
holds the event loop while it lists a record's keys.
