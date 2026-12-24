---
schema: 1
type: feature
scope: date-and-float-column-types
date: 2026-12-16
title: Date and float column types
---
Two column type tags, `DATE_TYPE` and `FLOAT_TYPE` (`threetears.core.collections.schema_backed`), so a table that
holds a calendar date or a float can be registered on every schema store. Before this a store refused such a table,
or sent the column down a default written for text. Build plan, with every site that reads a type tag:
`.prawduct/artifacts/build-plan-date-and-float-column-types.md`.

- A date is a `datetime.date` in a row: Postgres `date`, BigQuery `DATE`, ISO text under its own declared type in
  the SQLite store, SQLAlchemy `Date` in L1, ISO text in L2 and on the rail. Written from a `date` or ISO text; an
  instant is refused. A read narrows an instant to its date, because two transports decide by a column's name
  (`date_`), not its type.
- A float is a `float` in a row: Postgres `double precision` (cast spelled `float8`, one word), BigQuery `FLOAT64`,
  SQLite `REAL`, SQLAlchemy `Float(53)` in L1. Written from a `float`, an `int` or a `Decimal`; a `bool` and text are
  refused.
- A date may be a key column and a filter operand. A float is a value column only: `RowFilter`, key arrays and
  restore buckets refuse it. A stamped table keyed by a date is still refused (no bucket hash
  was added).
- Sites changed besides the stores: the L2 decoder, the rail's Arrow types, key text in the copy follower, the tier
  parity gate's samples and migrated types.
- Left as they were, each still refusing: a date or float `server_default` on a table that opts in to delta files, a
  run marker's prefix of either type, and a cascade to a child keyed by a date (Postgres refuses the statement).
- Tests: `packages/core/tests/unit/collections/test_date_and_float_columns.py`; new cases in
  `packages/core/tests/l3_contract.py` and `packages/core/tests/filtered_contract.py`, run unchanged by SQLite on
  the pool, Postgres and YugabyteDB in the integration suites and BigQuery against a real dataset.

## Consumer note
Nothing changes for a host that declares neither type. Not verified here: how the L3 rail's broker binds a date
parameter it receives as ISO text; a host that reads date columns over the rail should check it before relying on
it.
- After the boundary review: a float that is no finite number is refused on write (the SQLite store read a NaN back
  as NULL); the BigQuery store holds a lock a table while
  it creates or checks one, and the shared lock only for a swap; its four retry loops log each retry, and a registration publishes the schema in the same swap that unmarks the table.
