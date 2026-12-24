---
schema: 1
type: fix
scope: flaky-tests
date: 2026-12-24
title: Flaky tests fixed at their causes, five of them faults of the product or its test tools
closes: [pacepace/3tears#1444, pacepace/3tears#1445, pacepace/3tears#1490, pacepace/3tears#1491, pacepace/3tears#1508, pacepace/3tears#1547, pacepace/3tears#1556, pacepace/3tears#1557, pacepace/3tears#1560, pacepace/3tears#1577, pacepace/3tears#1585, pacepace/3tears#1602, pacepace/3tears#1628, pacepace/3tears#1630, pacepace/3tears#1631, pacepace/3tears#1666, pacepace/3tears#1673, pacepace/3tears#1683, pacepace/3tears#1398]
---
Found from testament's history of the pool (35 days) and the open issues. No retry, skip, or looser bound was added.

### The product or a shared test tool was at fault
- A load stopped at the first conflict YugabyteDB asks its client to retry (#1508, #1630).
- The unusable-index repair, run by every migrate run, did the same with a schema version mismatch (#1577).
- A keyed read's page of composite keys (#1666) and a keep record's rows (#1628) were worked through on the event loop.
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
- Row work in a test's own setup or checks on the event loop: #1444, #1445, #1547, #1585, #1602, #1631.

### Left open
- #1642: its child process hung once and left nothing to read. The test now says where the child stood.
- Two exclusive tests with a 5 ms bound (`test_refill_off_loop`, `test_delta_list_entries_off_loop`).
