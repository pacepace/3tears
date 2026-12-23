---
schema: 1
type: feature
scope: string-list-column-type
date: 2026-12-21
title: String list column type
---
One column type tag, `STRING_LIST_TYPE` (`threetears.core.collections.schema_backed`), so a table that holds a list
of strings can be registered on every schema store. Before this the BigQuery store had no declared type for an
`ARRAY<STRING>` column, and a Postgres table had to keep such a list as `jsonb`.

- A string list is a `list` of `str` in a row, in the order written: Postgres `text[]` (cast spelled `text[]`),
  BigQuery `ARRAY<STRING>`, the JSON text of the list under its own declared type in the SQLite store, SQLAlchemy
  `ARRAY(Text)` in L1 (which both L1 backends already held), a JSON list in L2 and on the rail.
- Written from a list or a tuple of strings. A bare string and a member that is no string are refused with
  `TypeError` at the write boundary, before any store is asked.
- A row with no list reads back `[]` on every store and tier. BigQuery stores no null array, and the L1 backends
  already read a null array as `[]`; the L3 read boundary and the L2 decoder now answer the same, so no tier hands
  back `None` where another hands back `[]`.
- A value column only: `RowFilter`, key arrays and restore buckets refuse it (each refuses a tag it does not
  list), and the rail's Arrow read has no type for it.
- Sites changed: the cast table, the write and read boundaries and the L2 decoder (`backends/schema_sql.py`); the
  tag, the L1 column and the row's Python type (`collections/schema_backed.py`); the declared type and its
  converter (`backends/sqlite_file.py`); the stored type (`backends/bigquery/values.py`); the tier parity gate's
  sample and migrated type (`testing/tier_parity.py`).
- Tests: `packages/core/tests/unit/collections/test_string_list_columns.py`; new cases in
  `packages/core/tests/l3_contract.py`, `packages/core/tests/unit/testing/test_tier_parity.py` and
  `packages/core/tests/unit/backends/test_bigquery_values.py`.

## Consumer note
Nothing changes for a host that declares no such column. A host that moves a `jsonb` list to this type needs a
migration of the stored column on Postgres, and its readers get `[]` where they got `None`.
