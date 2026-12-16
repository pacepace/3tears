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
- A date may be a key column and a filter operand. A float is a value column only: `RowFilter`, key arrays, run
  marker prefixes and restore buckets refuse it. A stamped table keyed by a date is still refused (no bucket hash
  was added).
- Sites changed besides the stores: the L2 decoder, the rail's parameter form and Arrow types, the fixed defaults a
  delta file may hold, key text in the copy follower, cascade key batches, run marker prefixes, the tier parity
  gate's samples and migrated types.
- Tests: `packages/core/tests/unit/collections/test_date_and_float_columns.py`; new cases in
  `packages/core/tests/l3_contract.py` and `packages/core/tests/filtered_contract.py`, run unchanged by SQLite on
  the pool, Postgres and YugabyteDB in the integration suites and BigQuery against a real dataset.

## Consumer note
Nothing changes for a host that declares neither type. Not verified here: how the L3 rail's broker binds a date
parameter it receives as ISO text; a host that reads date columns over the rail should check it before relying on
it.
