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
cannot see. The merge of develop replaced this line's fix with develop's own, shipped in v0.97.0: the reset floor is read once,
before the read's first page, and named in every page as a number. What it does and what a host must know are in the
CHANGELOG's v0.97.0 entry. This line keeps the plan test (`test_keyset_newest_pages_plan_live.py`).

## Consumer note
none: what a host sees is develop's fix, described in the CHANGELOG's v0.97.0 entry.
