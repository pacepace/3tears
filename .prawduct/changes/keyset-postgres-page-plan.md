---
schema: 1
type: fix
scope: keyset-postgres-page-plan
date: 2026-12-14
title: A versioned keyset read on Postgres reads each page's own rows, not the rest of its prefix
closes: [pacepace/3tears#1502]
---
`keyset_arrow_pages`' newest page orders `key ASC, epoch DESC`, which a Postgres primary key cannot carry. Once fewer
than about 12,000 rows of the prefix remained, the planner chose a bitmap heap scan and a full sort, reading every
remaining row on each page: 24,000 versions read as 97,437 rows, a quadratic tail on every versioned read. Two
conditions misled its estimate: the cursor named three ways at once, and the reset floor, a subquery whose value it
cannot see. On Postgres a versioned read now names its cursor by the row comparison alone and reads the table's reset
floor just before each page, naming it in the page as a number: 25,521 rows for the same read. A reset written while a
read runs hides on its later pages what it hides, and a page that a reset committed between its floor read and its
rows is read again under the new floor (the floor is read again after each page), so a page answers as of one floor. YugabyteDB statements are unchanged.

Chunk 01 shipped it, with the review fixes (the plan's file names, full-sample statistics in the plan test, the
newest-scope pin test reading the floor query as the table's).

## Consumer note
Every read answers what it answered before, and a versioned read on Postgres reads far fewer rows. Added:
`threetears.interfaces.keyed.keys.reset_floor` (the statement reading a table's reset floor) and
`newest_relation(..., floor=)`. Nothing a host must change.
