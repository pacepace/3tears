---
schema: 1
type: fix
scope: nearest-distance-order
date: 2026-12-24
title: A nearest read answers its rows nearest first on every store
closes: []
---
`read_nearest_statement`'s wrapper re-sorted the kept rows by the column its subquery was already ordered by, so
neither PostgreSQL nor YugabyteDB planned a sort and the answer's order was the vector index scan's: relaxed on
PostgreSQL (31 of 100 reads at k=40 out of order in the retracted-owner world), paged on YugabyteDB (2 of 100). It now
orders by `_nearest_distance + 0`, an order the subquery does not claim, so both engines sort the kept rows.
`read_nearest`'s dedupe keeps that order.

## Consumer note
None: nothing to change. A statement pinned as text ends in `+ 0`.
