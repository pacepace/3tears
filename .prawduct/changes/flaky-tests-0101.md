---
schema: 1
type: fix
scope: flaky-tests-0101
date: 2026-12-23
title: Four tests that passed only on retry wait for what they assert, or time what they bound
---

Four tests failed on the testament pool and passed on retry. Each was reproduced in a loop and its cause shown
before the fix; all four causes were the test's, none was a race in production code.

- `test_a_stopped_load_that_landed_nothing_is_confirmed_empty_with_no_l3_read` (core) read the copy's one ask after a
  fixed 50 ms sleep, while the writer answers only once its empty file is written and fsynced: 75 of 400 runs at
  `-n 8` saw no answer yet, and stacks taken at a stall sat in `os.fsync` past 2 s. It now waits for the answer.
  Every wait in its file is bounded by one 60 s hang cap, `_HANG_SECONDS`, instead of 5 s caps an fsync outlasted.
  After: 0 of 3,600 runs, 400 of them beside 24 CPU burners.
- `test_a_version_made_from_another_names_its_own_parts` (core) asked `part_names` of a superseded version it did not
  hold, racing the sweep the publish leaves on the store's thread: 37 of 2,000 runs, and 50 of 50 once that sweep was
  settled first. It holds the version with a lease, as the method's contract asks, and settles the sweep before the
  asks. After: 0 of 8,000 runs.
- `test_a_token_costs_within_twice_one_csprng_read` (nats) timed both sides on the wall clock, one after the other:
  beside 24 CPU burners a 9 ms run of tokens waited for a core in every run (wall 2.3-2.8x, the thread's CPU
  1.31-1.42x), 30 of 300 runs red. Both sides are timed turn about on the thread's CPU clock, under the same 2x bound.
  After: 0 of 400 runs beside the burners; a token made one CSPRNG read slower still fails it, 20 of 20.
- `test_a_duration_the_host_was_busy_for_every_time_could_not_measure` (core) scripted a host 50 ms late with one
  tick spanning the measured block, so the block's wall time rode on the lateness: beside 24 CPU burners its first
  attempt read 50.1-50.7 ms in 22 of 2,000 runs and missed the expected `50.0 ms` (0 of 2,000 with no burners). The
  scripted host now ticks end to end across the block, each tick exactly as late as the script says. After: 0 of
  6,000 runs beside the burners, and the whole file 20 times over (580 passed).
- The same file's scripted-host tests still read the process's real major page faults, so a real fault during a
  scripted block marked the window untrusted. With the real reading patched in a scratch run to report 5 faults a
  block, 15 of the file's 29 unit tests failed; with the fix, 0. The scripted host has its own disk-wait reading,
  scripted like its ticks, and the `scripted` fixture fails a test that scripts the host without reading it (tried:
  one call with the reading dropped errors at teardown). The tests that time the real host keep the real reading.
- `test_plans_and_calibrate.py` had the same gap in its two quiet-host tests of `best_seconds_interleaved`: with
  `resource.getrusage` wrapped in a scratch plugin to report 5 more faults at each read, both failed; with the fix,
  both pass. One fixture, `quiet_host`, scripts the host's idle loop and its page faults together. The two tests
  beside a real `HostTicker` fail under that plugin either way, as they should: a paging host is not to be trusted.
  No other test in the repo replaces `HostTicker` and then reads the real faults.

## Consumer note

none: tests only; no package's code or API changes.
