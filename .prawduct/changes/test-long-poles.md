---
schema: 1
type: perf
scope: test-long-poles
date: 2026-12-09
title: The slowest enforcement scans run in a fraction of their time, proving the same things
---
On the testament pool a run ends when its slowest single test ends, so the tests that ran for minutes set every run's
wall clock. This scope cuts them without proving less (plan `.prawduct/artifacts/build-plan-test-long-poles.md`).

### Chunk 01: enforcement gates
The private-binding scan reads a file's patch names and own objects in one walk; the public-API scan spells a statement
only to refuse it and walks each function once. Each scan's output over the workspace is identical to before.
`test_no_whole_reads` and `test_use_the_helper` (about 80 s each) are unchanged and filed as pacepace/3tears#1460. The
dict-state walk's speed-up is not part of this scope on develop: #1545 makes that walk cheap.

### Worker processes declined as uncacheable (#1463)
The copy's worker processes are declined as uncacheable in `.testament.toml` (owner ruling 2026-12-09): a forkserver
child, its start and its unix socket are never cacheable.

## Consumer note
No public API changes: every scan's output and every exported signature is as before.
