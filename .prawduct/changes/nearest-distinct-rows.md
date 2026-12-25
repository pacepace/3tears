---
schema: 1
type: fix
scope: nearest-distinct-rows
date: 2026-12-24
title: A nearest read answers k distinct rows whenever k distinct rows match
closes: [pacepace/3tears#1685]
---
On YugabyteDB a `ybhnsw` index scan whose rows a non-storage filter drops reads a second page, and the second page
repeats the last rows of the first: 56 of 100 reads at k=40 repeated a memory once half an owner's rows were retracted.
`read_nearest` keeps the nearest copy by the table's declared key and asks again for twice the rows while a repeat
leaves it short and the store may hold more (six doublings at most, then an ERROR). Each ask again is counted in
`threetears_nearest_widenings_total{table}`, registered as `retry_serialization_conflicts` registers its reruns, so
the read-cost of the repeats is a rate to watch before any read runs out. The one-statement joined read
drops a repeated ranked row with `DISTINCT ON` and counts the ranked rows so it can tell a short page from a repeat.
`threetears.core.testing.keyed_statements.decode_nearest` answers that statement in a unit test's store as the
database does, over the rows the test ranks. The no-whole-reads walk judges a function nested in a keyed helper
(the read asked again) as the helper's body, and a nested function in any other function as that function's code,
whatever its name.

## Consumer note
A unit test whose fake answers a joined ranked read with canned rows answers it with
`decode_nearest(sql, args).answer(rows)`; it fails on the ranked count otherwise. A relation with no declared key
is read as before.
