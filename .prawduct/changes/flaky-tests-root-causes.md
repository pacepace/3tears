---
schema: 1
type: fix
scope: flaky-tests-root-causes
date: 2026-12-24
title: Flaky tests fixed at their causes, some of them faults of the product or its test tools
closes: [pacepace/3tears#1444, pacepace/3tears#1445, pacepace/3tears#1490, pacepace/3tears#1491, pacepace/3tears#1508, pacepace/3tears#1547, pacepace/3tears#1556, pacepace/3tears#1557, pacepace/3tears#1560, pacepace/3tears#1577, pacepace/3tears#1585, pacepace/3tears#1602, pacepace/3tears#1628, pacepace/3tears#1630, pacepace/3tears#1631, pacepace/3tears#1666, pacepace/3tears#1673, pacepace/3tears#1683, pacepace/3tears#1398, pacepace/3tears#1489, pacepace/3tears#1543]
---
Found from testament's history of the pool (35 days) and the open issues. No test was skipped or deleted, and no bound on
speed or memory grew. What a test now tolerates that it did not:

- **Hang caps** (how long a test waits before it calls something hung). A pass run beside a held reload gets 20 s, not 5,
  in three tests of `test_copy_follower_reset_from_volume.py`: one took 2.72 s on a busy host (#1489), and 20 s is still
  under the 30 s the hold lasts, so a pass that waits for the reload fails. A newer term's start was judged by being done
  within 10 s; it is judged by the older round being cut, with 120 s as the hang cap (#1490). The parquet read's child is
  waited for 180 s, where the wait had no end (#1642).
- **Transactions run again on a conflict**, in tests against a real database. YugabyteDB asks its client to do this, and
  the test is the client. A `DELETE` in `test_helpers_against_postgres.py` and one in
  `test_runner_rebuilds_unusable_indexes.py`, six runs at most; each stamping transaction of
  `test_touch_last_epoch_concurrency_live.py`, five at most, as a production writer runs it: a deadlock still fails that
  test, so does any conflict on PostgreSQL, and so do conflicts in more than 1 in 20 on YugabyteDB.

### The product or a shared test tool was at fault
- A load stopped at the first conflict YugabyteDB asks its client to retry (#1508, #1630). So did the delete of the
  prefixes a load replaces; on a pod it is run again only once the hub names the SQLSTATE on its failed reply.
- The unusable-index repair, run by every migrate run, did the same with a schema version mismatch (#1577).
- What these run again was silent; it is now logged and counted.
- A keyed read's page of composite keys (#1666) and a keep record's rows (#1628) were worked through on the event loop.
  A keyed read `run_inline` drives stays inline, and no longer fails from 10,000 keys, or for changed rows asked in
  Arrow.
- The grant cache's cold fill (`load_all_grants`) copied every row twice. Its speed test, timed turn about with the bare
  read, was at 2.0x to 2.1x of its 2.0x bar on every run; without the second copy it is at 1.8x.
- The loop-stall guard dropped every stall of a suite whose wall clock is pinned, so it judged nothing in the pool's
  unit suite from 2026-12-22; and it charged a failed import with what had loaded inside it (#1557).

### The test was at fault
- Shared process state: log levels left by an earlier test (`tests/log_isolation.py` puts them back after each), a
  thread an earlier test left running refused by the evals' offline guard, another thread's memory in a tracemalloc
  peak (#1560).
- Order: a thread seen before it was started (#1673), a file damaged under the round that had it mapped (#1683), a
  breaker's probe answered before the second call reached it (#1398).
- The wall clock in place of the event: #1490, #1491.
- A control read that was itself approximate (#1556).
- Row work in a test's own setup or checks on the event loop: #1444, #1445, #1547, #1585, #1602, #1631, and the
  million rows a test of `test_epoch_range_readers.py` built (once in 307 runs); the collector's walk of a test's own
  million values, landing on the loop (#1543).
- The process's epoch clock, which never goes back, compared with the wall clock after a test that ran on a later one
  (`test_touched_scopes.py`; once in 283 runs).

### Left open
- #1642: its child process hung once and left nothing to read. The test now says where the child stood.
- Two exclusive tests with a 5 ms bound (`test_refill_off_loop`, `test_delta_list_entries_off_loop`).
- The standing-row tests freeze the cold rows they stand for, so they cannot see a collector's walk that a pod's own cold
  build of 100,000 rows may pay on its loop. Not measured in a pod-like process.
- The hub names no SQLSTATE that this repository can see for a refused transaction: its reply is the hub's to change.

## Consumer note
- The hub should name `sqlstate` on a failed reply refused with 40001 or 40P01, as it does for a constraint violation.
  Until it does, a pod's delete of the prefixes a load replaces still stops at the first refusal.
- Once the hub names it, code that catches only `DataLayerUnavailableError` around any statement, a read or a write, to
  try it again, should also catch `asyncpg.SerializationError` and `asyncpg.DeadlockDetectedError` (a pod's
  `start_when_needed(retry_on=...)` among them).
- A call that commits as it goes raises `DataLayerUnavailableError` for those two, since what committed before the
  refusal stays. On a direct pool: a load (the delete of the prefixes it replaces included), a batch of several
  statements run statement by statement, and a bulk upsert, delete or gone mark of several statements on no
  transaction. On BigQuery: a batch of several statements run statement by statement. Each raised the asyncpg error
  there. Read what landed before running one again. A batch of one statement keeps the database's error on every
  store, as a bulk write of one statement does: nothing of it landed, so it may be run again.
- A suite that loads the loop-stall guard and pins its wall clock starts judging stalls again, and may show one that was
  hidden.
