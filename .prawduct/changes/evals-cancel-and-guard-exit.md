---
schema: 1
type: fix
scope: evals-cancel-and-guard-exit
date: 2026-12-15
title: A second cancel is never lost to a renewal's timing, and a cancelled re-grade releases its guard
---
Found by the code review paired with the cumulative review of the evals line before it merges into develop.

`JobLeases` handed a job the cancel request it last read through `_Held.requested`, a field the lease pool's threads
wrote (a renewal's read, an own write's read) and the loop read later. A renewal whose verdict reached the loop after
an own write had found a further request handed that request over under the first one's reason, and marked the first
handed: the job heard one cancel instead of two, so a run drained when a second cancel should have cut it. Each read
now carries the request it found to the loop (`_CancelAsked`), and the hold remembers every request handed, so each is
handed over once with its own reason, in whichever order the two paths report them.

`RegradeGuard.__aexit__` stopped its renewal with a bare cancel and `gather`; a second cancel landing there, or while
the release was written, skipped the release, and every re-grade of the result was refused for up to a lease. The exit
now waits on the renewal with `asyncio.wait`, makes the release in a `finally` through `wait_through_cancellation`, and
raises the cancellation once the release has ended.

The unit selections outside the pool (`scripts/test.sh`, `scripts/ci-unit-tests.sh`) also leave out the statistics
certification's `long_simulation` shards, as the pool's unit suite does.

## Consumer note
Nothing to change. A job may now hear a further cancel it used to miss: the job's own rule (a run's first cancel
drains it, a further one cuts it) is unchanged.
