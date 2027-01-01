---
schema: 1
type: chore
scope: reusable-test-results
date: 2026-12-27
title: Five reads of the clock outside any test are gone, so the pool can reuse far more of the unit suite's results
---

The testament pool reuses a test's result only when nothing outside the tree could have changed it. A clock read at import
or in a hook counts against every test of the process, and five places in the tests made one (#1705, steps 4 and 5):

- **The two warm-up reads of a page**, in the root `conftest.py` and in `packages/search/tests/conftest.py`. With no latest
  date given, trafilatura reads today's. Both now give one. The warm-up still pays the first read's cost: 118 ms, and 1.5 ms
  for the read after it.
- **Three row epochs made at import**, in `test_copy_upsert_door.py`, `test_gone_markers_by_copy.py` and
  `test_upsert_many_door.py`. The first and the last are constants. `test_gone_markers_by_copy.py` draws its own in each
  test, because its writes commit in a real `CallerTransaction`, which refuses an epoch over five minutes old. #1705 gives a
  constant for all three; that passes on the pool, whose clock is pinned before it, and fails on a real clock.

In a pool run of the changed files and all of `packages/search`, 975 of 1,129 tests can now be reused.

**A test's own database no longer holds the event loop** (step 2). `TestTheVisibleSet` in agent-acl ran its DuckDB statements
on the loop: its longest turn was 114 to 133 ms, against the loop guard's 250, and it is the one contradicted result testament
could not explain. Its statements run on a thread now (`ThreadedDuckDB`), and the longest turn is 8 to 11 ms. That the guard
was the cause is likely, not proven: the failure's text was not kept.

Left on #1705: the merges of step 1, the census of step 3, and step 6 (the shared Arrow store's piece server).

## Consumer note

none: only tests, their fixtures and this record change; nothing a consumer installs differs.
