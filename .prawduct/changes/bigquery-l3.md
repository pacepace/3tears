---
schema: 1
type: feature
scope: bigquery-l3
date: 2026-12-13
title: BigQuery L3
---
`threetears.core.backends.BigQueryL3Backend`: the tables of one BigQuery dataset as the durable tier, held to the
contract suite the Postgres and SQLite stores keep (`packages/core/tests/l3_contract.py`, unchanged). Operator
guide: `docs/adoption/core-bigquery.md`. Build plan, with every BigQuery behaviour it rests on as measured:
`.prawduct/artifacts/build-plan-bigquery-l3.md`.

- Opened by `l3_store("bigquery://<project>/<dataset>[?location=<location>]")`, behind the new `bigquery` extra
  (`google-cloud-bigquery`, `google-api-core`). Satisfies `L3Backend`, `DurableStore`, `SchemaRegisteringStore`,
  `BulkDurableStore`, `TruncatingStore` and `OrderedDurableStore`.
- A registered table is created as declared, or the stored one checked, the first time it is used. A stored table
  may gain a nullable or defaulted column (added, default set, stored rows filled; a label on the table lets
  another store finish a fill its starter left). Any other difference raises `BigQueryStoreFormatError`.
- BigQuery enforces no key. The store checks the primary key, unique constraints, unique indexes and declared
  `NOT NULL`, and raises the `asyncpg` exception Postgres raises. Every write that could insert updates the table's
  one-row lock table first, so two writers collide and the later is run again for up to `write_wait` seconds.
- A caller's transaction is a BigQuery session: failed on its first error (25P02), bounded by `transaction_limit`
  (25P04), and rolled back by a blocked writer once it is older than the limit. Transactions do not nest.
- Raw statements written for Postgres are rewritten to GoogleSQL (placeholders, quoted names, casts, literals,
  `= ANY` / `<> ALL`). One holding `ON CONFLICT`, `RETURNING`, `DISTINCT ON` or a row lock is refused naming it
  before any job is sent. A parameter is typed by its cast, else by the registered column the statement sets it
  against, else by its value.
- `schema_sql` gains `upsert_shape`, `cas_upsert_columns` and `ordered_upsert_columns`, the upsert rules the SQL
  stores already applied, extracted so the three stores share them.
- The GIN-predicate gate no longer counts GoogleSQL's `@@row_count` system variable as a full-text match.
- Tests: unit tests on the pool; the contract and the store's own behaviour (two writers, abandoned transactions,
  cancelled writes, migrations, a speed test at 100,000 rows) against a real dataset, listed in `HERE_FILES`.

## Consumer note
Nothing changes for a host on Postgres, SQLite or git. A host adopting the store installs `3tears-core[bigquery]`,
gives the process application default credentials for the project, and names the dataset in its L3 URL. The store
keeps labels named `tt3_*` on its tables and a table named `<table>__tt3_lock` beside each; leave both alone.
Versioned tables, stamped row epochs, moveable columns and text-search columns are refused at registration.
