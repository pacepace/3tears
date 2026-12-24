---
schema: 1
type: fix
scope: flaky-ms-loop-holds
date: 2026-12-24
title: A loop hold of a few milliseconds passes if any one of three runs is under the limit
---
The owner's ruling of 2026-12-24, relayed by the coordinating session: "yes, again as a PR to open but not merge". A test
that bounds a loop hold of a few milliseconds passes if any one of three runs of the same work is under the limit.

- **Why.** Such a test counts the CPU the process spent over each gap of a ticker, and the kernel charges some of its own
  time to whichever threads are running. On one quiet pool runner 54 refills of the same 33,786 rows held the loop
  1.8-2.8 ms in 50 runs, up to 4.1 ms in three and 8.6 ms in one, against a limit of 5 ms.
- **What.** `own_hold()` (`packages/core/tests/own_hold_support.py`) runs the work up to three times, stops at the first
  run under the limit and judges the least. Used by the refill, the delta list's entries, the keyed read at the
  production cap (#1503), four bulk writes and the change-log walks.
- **What it still catches.** No limit moved. A hold the code makes is in all three runs: with the refill's coerce, the
  list's entries or the keyed read's reply put back on the loop, all three runs are over and the test fails.
- **What it cannot see.** A hold the code makes in some runs and not in others.

#1503 stays open until its test has run clean on the pool for a while: its failure was not reproduced.

## Consumer note
none: only this repository's own tests change.
