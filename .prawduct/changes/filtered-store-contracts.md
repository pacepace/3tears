---
schema: 1
type: feature
scope: filtered-store-contracts
date: 2026-12-13
title: Filtered store contracts
---
Three optional store contracts over one filter, `threetears.core.backends.row_filter.RowFilter`, so a host reads
and deletes by more than equality without writing SQL for one engine. Operator guide:
`docs/adoption/core-sqlite.md#rows-by-a-filter`. Build plan, with the BigQuery behaviour it rests on as measured:
`.prawduct/artifacts/build-plan-filtered-store-contracts.md`.

- `RowFilter`: `equals` (None is a null), `among`, `not_among`, `not_null`, `like_any`, `older_than` and `within`
  (a `Membership` in another registered table). Checked against the registered schema before any statement; each
  store spells the conditions for its engine.
- `FilteredReadingStore.fetch_where`: the rows a filter names, paged in key order by the declared index the
  filter's equality leads, or the newest by a column in one statement. Postgres, SQLite and BigQuery.
- `FilterDeletingStore.delete_where`: the rows one filter or any of several names, in one transaction, answering
  the count. A filter with no condition is refused. Postgres and SQLite read a page of keys and delete those rows
  by key until none is named, so no statement names more rows than a page; BigQuery runs one `DELETE` for as many
  filters as a job's parameters hold.
- `NearestReadingStore.fetch_nearest`: the rows nearest a vector among those a filter names, by cosine or
  euclidean distance, each with its distance. Refused unless the filter pins a column to a value and the table
  declares a vector index of the column. Postgres reads through `threetears.core.keyed.point.read_nearest`;
  BigQuery through `VECTOR_SEARCH`, leaving out the rows BigQuery would fail on (no vector, another width, all
  zeros under cosine). SQLite does not offer it.
- The no-whole-reads gate passes one new shape, ruled by the owner (`.prawduct/owner-rulings.md`, 2026-12-13):
  `read_nearest` in `SqlL3Backend.fetch_nearest`, with a literal `Nearest(...)`, after the call to
  `nearest_checked`.
- Tests: one contract suite (`packages/core/tests/filtered_contract.py`) run unchanged by the SQLite store on the
  pool, by Postgres and YugabyteDB in the integration suites and by BigQuery against a real dataset.

## Consumer note
Nothing changes for a host that uses none of the three. The keyed helpers (`threetears.core.keyed`) stay Postgres
only; a host that must run on more than one engine reads and deletes through these contracts. A nearest read needs
a declared vector index of the column and a filter that pins a column, on every store.
