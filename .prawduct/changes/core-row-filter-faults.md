---
schema: 1
type: fix
scope: core-row-filter-faults
date: 2026-12-24
title: Filtered reads and deletes, SQLite decimals, constant defaults and a saved empty list agree on every store
closes: [pacepace/3tears#1661]
---
Seven faults in core read from the v0.101.0 code (pacepace/3tears#1661), each reproduced by a failing test on the
stores it touches (the shared `packages/core/tests/filtered_contract.py` on SQLite and Postgres; BigQuery by its
unit statement tests, since its live contract needs a project) before the fix.

- `delete_where` (`row_filter.delete_named`, both stores) reads the key of every row a filter the delete can change
  names before any row goes: a `within` membership in the table deleted from, or in a table whose declared foreign
  keys cascade (`CASCADE` / `SET NULL`) from a row the delete reaches. So such a filter judges the rows as they were
  (Postgres, SQLite). Every other filter names the same rows whatever went before it, and is read and deleted a page
  of keys at a time, holding one page however large the cull. BigQuery refuses a later job's self-membership, which
  would judge what earlier jobs left.
- `TableSchema.keyset_order` pages only on columns no row is null in, so `fetch_where` and `scan` lose no row.
- A `None` in `among` / `not_among` names the null and is never bound into a set.
- The SQLite store declares every `NUMERIC` column with an exact decimal collation: orders, comparisons,
  `min`/`max`, keys and unique indexes are by value. A stored table without it is refused as a change to migrate.
  The file then needs the collation to compare those columns; `sqlite_file.register_decimal_collation(conn)`, which
  the store's own connections call, gives it to a script's connection, and the refusal's "Migrate the file" names it.
  Kept over an order-preserving text encoding: one keeping the written text holds `1.5` and `1.50` as two keys, one
  written at the column's scale has no form for a `NUMERIC` without a declared scale, and either changes the format.
  `docs/adoption/core-sqlite.md` says what needs the collation and how to migrate a table made before it.
- `fetch_where` with a limit and no `newest_by` pages by the primary key on every store.
- A date or string-list `server_default` is refused at declaration unless it is a constant every store keeps; the
  SQLite and BigQuery stores spell a constant default by the column's type (`schema_sql.default_literal`,
  `default_value`).
- A string-list row saved as `None` is kept in L1 through `schema_sql.read_string_list`, the read paths' rule.

Siblings found and fixed by the same rules: SQLite `equals`/`among`/`not_among` on a decimal compared text;
SQLite `min`/`max`, a decimal primary key's scan order and upsert conflict, and a unique index over a decimal
compared text; a SQLite default of a quoted boolean (`'t'`), a non-canonical uuid or a Postgres-written instant was
stored so it read back wrong or compared wrong; SQLite refused a `NULL` default; BigQuery wrote a quoted date,
instant, boolean or integer default as a `STRING`; BigQuery's multi-job delete had fault 1's shape.

## Consumer note
A SQLite store file whose table has a `NUMERIC` column created before this release is refused at collection build
(`SqliteStoreFormatError` naming the column): rebuild that table on a connection that has called
`register_decimal_collation` (`docs/adoption/core-sqlite.md`, "Migrating a file"), or move the file aside. Any client
that compares those columns needs the collation registered. A date or string-list
column declaring another default raises `ValueError` at import. `fetch_where(limit=...)` answers key order.
