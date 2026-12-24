# 3tears: the BigQuery L3

`threetears.core.backends.BigQueryL3Backend` -- the tables of one BigQuery dataset as the durable tier (L3), for an
application whose durable data is in BigQuery already. Part of [`core`](core.md), an L3 beside `SqlL3Backend`
(Postgres or YugabyteDB), the [SQLite store](core-sqlite.md) and the [git store](core-git.md); when to choose each
is in [Choosing an L3](core-sqlite.md#choosing-an-l3).

It keeps the same contract suite the Postgres and SQLite stores keep (`packages/core/tests/l3_contract.py`, run
unchanged), so the same collections run on it and a deployment moves to or from Postgres by the L3 URL in its
configuration. It is not a row store: every statement is a BigQuery job, and a job takes seconds. Read
[What it costs](#what-it-costs) before choosing it.

## Use

Install the extra: `3tears-core[bigquery]`.

```python
from threetears.core.backends import l3_store
from threetears.core.collections.registry import CollectionRegistry

async with l3_store("bigquery://my-project/my_dataset?location=US") as store:
    registry = CollectionRegistry()
    registry.configure(l1_backend=l1, l2_client=l2, l3_pool=store)
    orders = OrderCollection(registry, config)          # a SchemaBackedCollection
    await orders.save_entity(orders.create(row))
```

`bigquery://<project>/<dataset>[?location=<location>]` names the project billed for the jobs and the dataset that
holds the tables. The client finds its credentials as Google's libraries do (application default credentials).
`l3_store(url, write_wait=..., transaction_limit=...)` passes the two settings below; `BigQueryL3Backend(client,
"project.dataset")` is the same store over a client the application built.

A `SchemaBackedCollection` registers its `TableSchema` when it is built. A `DurableStoreCollection` has none, so the
deployment registers its table's first (`store.register_schema(name, schema)`), as on the SQLite store. Register
every table at startup, before any transaction: see [Transactions](#transactions).

## Tables

`register_schema` asks BigQuery nothing (it runs on the event loop). A table is created, or checked against the one
the dataset holds, the first time it is used.

- **Created** as declared: each column's type, required unless the schema says `nullable` (a key column always),
  its `server_default` (`now()`, `true`/`false`, `gen_random_uuid()`, a number or a quoted literal; another default
  is refused at registration), clustered by its key. A calendar date (`DATE_TYPE`) is a `DATE` and a float
  (`FLOAT_TYPE`) a `FLOAT64`. A list of strings (`STRING_LIST_TYPE`) is an `ARRAY<STRING>`; BigQuery stores no
  null array, so a row written with no list holds the empty one, and every store reads such a row as `[]`.
- **A stored table may gain a column** that is nullable or has a default. BigQuery adds a column only as nullable
  and without a default, so a defaulted one is added, given its default, and the rows already stored are then given
  the value. The three steps are not one transaction: until they finish a reader may see a null in the new column.
  A store that finds the work unfinished (the process that began it died) finishes it.
- **Any other difference is refused** (`BigQueryStoreFormatError`, naming it): a column the schema no longer
  declares, a column under another type, a new column that is required and has no default. The store rewrites no
  table on its own; migrate it.
- **Uniqueness is the store's work.** BigQuery enforces no key. The primary key, unique constraints and unique
  indexes (a partial one's `WHERE` and `nulls_not_distinct` included) are checked inside the transaction that
  writes, and a write that breaks one raises `asyncpg.UniqueViolationError` naming it. A unique constraint or index
  declared over a table that already holds a value twice is refused the first time the table is used
  (`BigQueryStoreFormatError`); remove the duplicates.
- **Required columns.** A write through the store is held to the declaration: a null in a key column or a column
  not declared `nullable` raises `asyncpg.NotNullViolationError`.
- **Labels.** The store keeps labels named `tt3_*` on its tables (a column still being given its default, a unique
  constraint found clean), and one one-row table named `<table>__tt3_lock` beside each. Leave both alone.

## Writers

BigQuery lets two transactions write one table at once only if neither sees the other's rows, which is how one key
would be inserted twice. So every write that could insert a row first updates the table's lock row, and BigQuery
then ends the later of two such writers. The store runs the ended write again, for up to `write_wait` seconds
(default 60), and then raises `asyncpg.SerializationError`. The effect is one writer a table at a time, across
every process on the dataset.

## Transactions

`store.transaction()` and `store.acquire()` hand out a connection, passed as `conn=` to the structured operations
and taking raw statements itself, as an asyncpg connection does. A transaction is a BigQuery session.

- A statement that fails leaves the transaction failed, as on Postgres: every later statement raises
  `asyncpg.InFailedSQLTransactionError` and the block's end rolls back.
- Inside a transaction a collision with another writer is raised to the caller (`asyncpg.SerializationError`), not
  retried: the store cannot replay the block. Run the block again.
- `execute_batch(..., transaction=False)` commits each statement as it runs. When another writer ends one of them, the
  batch raises `DataLayerUnavailableError`, not `asyncpg.SerializationError`: the statements before it stay committed, so
  read what landed before sending the batch again.
- **Transactions do not nest.** BigQuery has no savepoint; a transaction opened on a connection that holds one is
  refused (`RuntimeError`).
- **A transaction reads no table made after it began.** The store creates or checks every registered table before a
  transaction begins. A table registered while a transaction is open is refused inside that transaction
  (`RuntimeError`, saying so, and the transaction is failed); run the transaction again.
- **While a transaction is open, every table it wrote is closed to every other writer**, and BigQuery keeps it so
  after the process is gone. So a transaction may live `transaction_limit` seconds (default 300): past it its own
  store refuses its statements (SQLSTATE 25P04) and rolls it back, and a writer blocked by a transaction older than
  the limit plus half a minute rolls it back itself. A process killed mid-transaction therefore blocks the tables it
  wrote for about five and a half minutes at the default.
- A write outside the transaction its own task holds is refused rather than left to wait on itself; pass `conn=`.

## Raw statements

`fetch` / `fetchrow` / `fetchval` / `execute` / `execute_batch` take statements written for Postgres and rewrite
them: `$n` placeholders to named parameters, `"quoted"` names to backticks, `::type` casts to `CAST` (or to the
parameter's type), string literals, and `= ANY(...)` / `<> ALL(...)` to `IN UNNEST(...)` / `NOT IN UNNEST(...)`.

A statement holding a construct with no GoogleSQL form is refused with a `ValueError` naming it, before any job is
sent: `ON CONFLICT`, `RETURNING`, `DISTINCT ON`, a row lock (`FOR UPDATE`, `FOR SHARE`), `ANY` or `ALL` under any
other comparison, a cast to a type BigQuery has no form of, and `#` outside a literal. A Postgres function BigQuery
lacks is not read by the store: BigQuery refuses it by name.

BigQuery binds no parameter without a type. A parameter takes its type from the first of: the cast written on its
placeholder (`$1::jsonb`); the registered column the statement sets it against (`SET data = $1`, `WHERE id = $1`,
`WHERE id = ANY($1)`, a column's place in `INSERT INTO t (...) VALUES (...)`), when the statement names that
column's table; the Python value. A `None` none of them types is written into the statement as `NULL`.

A raw `INSERT` is BigQuery's own: it checks no key, nothing the table declares unique, and no declared `NOT NULL`
on a column added after the table was created. Insert through `upsert` / `upsert_many`.

## Rows by a filter

The store reads and deletes the rows a `RowFilter` names and reads the rows nearest a vector, with the answers the
Postgres store gives: see [Rows by a filter](core-sqlite.md#rows-by-a-filter). What differs here:

- `fetch_where` is one job a page, and `newest_by` one job.
- `delete_where` is one `DELETE` whose `WHERE` joins the filters with `OR`, for as many filters as a job's 8,000
  parameters hold; more filters than that are more jobs in one transaction. It does not page by key: a job a page
  would cost seconds each, and BigQuery bounds no statement by an index.
- `fetch_nearest` is one `VECTOR_SEARCH` over the rows the filter names. The vector column is an `ARRAY<FLOAT64>`.
  The declared vector index is still required, so a table moves to or from Postgres unchanged, but the store builds
  none: the search compares every row the filter names. BigQuery fails a search that meets a row whose array is
  empty or of another width, or under cosine distance all zeros; the store leaves such rows out, as Postgres does.

## What it costs

- **Seconds a statement.** A read by key is one job (about a second). A write that could insert is one script job
  of about five seconds.
- **One writer a table at a time.** Writers of one table queue behind each other; writers of different tables do
  not.
- **Every uniqueness check scans the constrained columns.** BigQuery has no index. A read by key is bounded by the
  table's clustering, nothing else is.
- **Bulk writes** go several thousand rows a job (at most 8,000 parameters and 6 MB a job) and, past one job, in one
  transaction of the call's own.

Put L1 and L2 in front of it and write through the collections' flush, as with any L3: what is slow here is the
durable write, not the read your code makes.

## Limits

- Versioned tables, stamped row epochs, moveable columns and text-search (`tsvector`) columns are refused at
  registration: they are Postgres features.
- Non-unique indexes and foreign keys are not kept (BigQuery has neither).
- Whether a column may be null is not compared for a table that already exists; writes through the store are held
  to the declaration either way.
- During a rolling deploy, a process still running the older declaration does not check a unique constraint the
  newer one declares.
- The collection features built on Postgres-only statements (change notes, scope epochs, delta files, Arrow copies,
  partition loads) are Postgres features, as on the SQLite store.

## Testing against BigQuery

The contract and the store's own behaviour are tested against BigQuery itself, on the machine that holds the
credentials, never on the shared pool:

```
THREETEARS_TEST_BIGQUERY_PROJECT=<project> ./scripts/test-integration.sh --here -k bigquery
```

Each run makes a dataset of its own in the project, named `tt3_l3_run_<run>`, and deletes it with everything in it
when the run ends, so any number of runs may share a project. A run that died leaves its dataset: its tables expire
after a day, and the next run deletes any such dataset more than a day old. The credential needs to run jobs and
to create and delete datasets in the project. `THREETEARS_TEST_BIGQUERY_LOCATION` names a location other than the
client's default. Without the project variable the tests skip.

A credential that may not create a dataset names one that exists in `THREETEARS_TEST_BIGQUERY_DATASET`. The run
then makes and deletes only tables in it. The store's own tests name their tables by the run, but the contract
suite's tables (`l3c_*`) are the same for every run, so only one run may use that dataset at a time.
