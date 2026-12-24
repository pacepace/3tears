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
leaves it short and the store may hold more (six doublings at most, then an ERROR). The one-statement joined read
drops a repeated ranked row with `DISTINCT ON` and counts the ranked rows so it can tell a short page from a repeat.

## Consumer note
None: nothing to change. A relation with no declared key is read as before.
