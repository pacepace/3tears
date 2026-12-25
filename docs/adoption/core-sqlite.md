# 3tears: the SQLite L3

`threetears.core.backends.sqlite_file.SqliteL3Backend` -- one SQLite file as the durable tier (L3), for a
deployment of one process on one machine. Part of [`core`](core.md), an L3 beside `SqlL3Backend` (Postgres or
YugabyteDB, directly or through the NATS proxy) and the [git store](core-git.md).

## Choosing an L3

| L3 | Use it when | Collections over it |
|---|---|---|
| `SqlL3Backend` (Postgres / YugabyteDB) | many pods, many writers, data a platform shares; migrations, indexes, SQL | `SchemaBackedCollection`, `DataStore`, `DurableStoreCollection`; every feature (change notes, scope epochs, delta files, Arrow copies, partition loads) |
| `SqliteL3Backend` (a file) | one process on one machine, no database server and no NATS: a local tool's state (queues, ledgers, watches) that must survive a restart | `SchemaBackedCollection` and `DurableStoreCollection`: save, read, compare-and-swap, delete, scans, many-row writes, a caller's transaction |
| `BigQueryL3Backend` (a dataset; [the BigQuery L3](core-bigquery.md)) | the durable data is in BigQuery already; every statement is a job of seconds and a table has one writer at a time, so not as a row store | `SchemaBackedCollection` and `DurableStoreCollection`: the same operations as the SQLite store, across many processes |
| `GitDurableStore` (a working tree) | authored data that wants git's history, diffs, reverts and hand edits | `DurableStoreCollection`; one commit per change set, one writer per repository |

The same collections run on SQLite and on Postgres: moving a deployment from one to the other is the L3 URL in its
configuration (`l3_store`, below) and, on many machines, an L2. What both stores owe a collection, and what all
three owe, is one contract suite (`packages/core/tests/l3_contract.py`) each store runs unchanged:

- every L3 (Postgres, SQLite, BigQuery, git): a row written whole and read back, the conflict mode a write asks for, the
  compare-and-swap on `date_updated`, deletes, composite keys, equality scans, many rows at once, a transaction
  committing whole or not at all, and a `DurableStoreCollection` over it with L2 and without;
- the schema stores (Postgres, SQLite, BigQuery): typed values from the registered `TableSchema` (UUID, `NUMERIC` as
  `Decimal`, bytes, a calendar date, a float, a list of strings, a naive instant read as UTC), an update rewriting the columns it names and keeping the rest,
  immutable columns, the schema's conflict mode, the NULL-safe and the ordered compare-and-swap, the unique indexes
  and constraints and the `NOT NULL` columns the schema declares (refused as the same `asyncpg` exceptions on each),
  truncate and raw SQL.

## Rows by a filter

`DurableStore.scan` reads by equality. For the rest a store takes a
`threetears.core.backends.row_filter.RowFilter`: the rows of one table that meet every condition given. No method
takes SQL, and the Postgres, SQLite and BigQuery stores give the same answers (one contract suite,
`packages/core/tests/filtered_contract.py`, each store runs unchanged).

```python
from threetears.core.backends.row_filter import Membership, RowFilter

stale = RowFilter(
    equals={"region": "north"},                    # None matches a null
    among={"kind": ["draft", "held"]},             # not_among: none of these, and never a null
    not_null=["owner_id"],
    like_any={"title": ["Re:%", "Fwd:%"]},
    older_than={"date_seen": cutoff},              # null or before the instant
    within=[Membership("owner_id", "owners", "id", equals={"active": False})],
)
rows = await store.fetch_where("notes", stale, columns=["id", "title"])
newest = await store.fetch_where("notes", stale, newest_by="date_updated", limit=20)
gone = await store.delete_where("notes", stale)    # or a sequence of filters: a row any of them names
```

| | Postgres / YugabyteDB | SQLite | BigQuery |
|---|---|---|---|
| `fetch_where` (`FilteredReadingStore`) | paged by the declared index the filter's equality leads (never by one holding a nullable column past that lead); with a `limit`, by the primary key | the same | one job a page; with a `limit`, by the primary key |
| `delete_where` (`FilterDeletingStore`) | a page of the named rows' keys read and those rows deleted by key, until the filter names none; a filter naming rows by a membership in the table itself (or in a table its declared foreign keys cascade into) has every named key read first, so every filter judges the rows as they were | the same | one `DELETE` job for as many filters as its 8,000 parameters hold; past that, a filter naming rows by a membership in the table itself must come in the first job (refused otherwise) |
| `fetch_nearest` (`NearestReadingStore`) | pgvector, by the column's declared index | not offered | `VECTOR_SEARCH` |

- **A delete is one transaction**, the caller's (`conn=`) or the call's own. A filter with no condition is refused
  (`ValueError`): that is `truncate`. On Postgres a versioned table is refused, as every delete of one is.
- **Declare the index the filter needs.** On Postgres and SQLite a read or delete is as fast as the declared index
  its equality conditions lead. BigQuery has no index: a filter scans what the table's clustering does not bound.
- **The nearest rows.** `await store.fetch_nearest("chunks", "embedding", vector, RowFilter(equals={"state":
  "CA"}), limit=10)` answers `(row, distance)` pairs, nearest first, by `"cosine"` (the default) or `"euclidean"`
  distance; rows at one distance come in no promised order. The read is refused (`ValueError`) unless the filter
  pins a column to a value (`equals`, not `None`), the table declares a vector index of the column (`hnsw`,
  `ivfflat` or `ybhnsw`), the vector is as wide as the column and finite, and `limit` is within the store's page. A
  row holding no vector is never answered, nor under cosine distance a row holding all zeros. pgvector keeps single
  precision, so the two stores agree on a distance to about seven digits.

## Use

```python
from threetears.core.backends import l3_store
from threetears.core.cache import SQLiteBackend
from threetears.core.collections import NO_L2
from threetears.core.collections.registry import CollectionRegistry

async with l3_store("sqlite:////var/lib/app/state.sqlite") as store:   # or a postgresql:// DSN
    registry = CollectionRegistry()
    registry.configure(l1_backend=SQLiteBackend("app"), l3_pool=store)
    queue = QueueCollection(registry, config, NO_L2)     # a SchemaBackedCollection; NO_L2 on one machine
    await queue.save_entity(queue.create(row))
```

`sqlite:////abs/path` is an absolute path and `sqlite:///rel/path` a relative one (what follows the third slash is
the path as written). `SqliteL3Backend(path)` with `open()` / `close()` (or `async with`) is the same store without
the URL.

A `SchemaBackedCollection` registers its `TableSchema` with the store when it is built. A `DurableStoreCollection`
has no schema of its own, so the deployment registers its table's before the first read or write, as it would declare
the table to Postgres:

```python
store.register_schema(WATCHES.name, WATCHES)          # WATCHES: the table's TableSchema
watches = WatchCollection(registry, config, NO_L2)    # a DurableStoreCollection over "watches"
```

Build the collections at startup, before any transaction: registering a table the file must create or change while
a transaction is open on the store is refused (`RuntimeError`), since the change would wait for a transaction that
cannot commit while the event loop waits on the change.

## The file

- **Durable.** Write-ahead log, every commit synced (`synchronous=FULL`): a write that returned is in the file after
  the process is killed with SIGKILL (`tests/unit/backends/test_sqlite_l3_survives_kill.py` kills a writer after
  each kind of write and finds it).
- **One process.** `open()` takes an exclusive `flock` on `<path>.lock`; a second process gets
  `SqliteStoreLockedError`. The kernel drops the lock when the holder dies, however it dies.
- **Within the process**, writes take one lock (a statement, or a whole transaction); reads use a second
  connection and see the last commit without waiting for a writer. Statements run on worker threads, and a
  statement runs to its end even when the task awaiting it is cancelled (a timeout, shutdown): the lock is released
  after it, so a cancelled write is committed whole or rolled back whole, never half. A write outside the
  transaction its own task holds is refused rather than left to wait on itself. A task started inside the
  transaction (`create_task`, `gather`) is another task: a write it makes without `conn=` waits for the
  transaction, so hand it the transaction's `conn`. A connection from `transaction()` or `acquire()` refuses every
  statement once its block has ended.
- **Format.** The file's `user_version` is the store's format; a file of another format, or one another program
  wrote, is refused (`SqliteStoreFormatError`) rather than misread.
- **Tables.** A collection's `TableSchema` is registered when it is built (`register_schema`), which creates its
  table, or checks the stored one: a new nullable column, or one with a constant default, is added; a dropped or
  retyped column, a new required one, or a new one defaulted to `now()` (SQLite adds no column whose default is an
  expression, and rebuilding the table would read every row) is refused with the difference named. Declare such a
  column nullable, or migrate the file. Columns the schema does not declare
  `nullable` are `NOT NULL`. The schema's unique indexes (a partial one's `WHERE` included, `nulls_not_distinct`
  kept) and unique constraints are created, on a stored table too, since they decide which rows the store accepts;
  stored rows that break one are refused at registration, naming it (`SqliteStoreFormatError`). Other indexes and
  foreign keys are not created: on one machine's small tables they are a matter of speed, and Postgres keeps them
  through its migrations. `server_default` is spelled for `now()`, a quoted literal, a number and `true`/`false`;
  another default is refused at registration.
- **Errors.** A write the table's constraints refuse raises the `asyncpg` exception Postgres raises for it:
  `asyncpg.UniqueViolationError` for a key or a unique value already held, `asyncpg.NotNullViolationError` for a
  missing required value. Code that catches a duplicate on Postgres catches it here.
- **Health.** `await store.health()` answers while the file reads and raises when it does not, for a readiness probe.
- **The decimal collation.** Every `NUMERIC` column is declared `COLLATE tt3_decimal`, a collation the store
  registers on its own connections. The file needs it to compare those columns: a connection without it reads the
  rows, but SQLite refuses (`no such collation sequence`) any statement that compares, orders or indexes such a
  column -- a `WHERE` or `ORDER BY` over it, an `INSERT` into a table whose key or unique index holds it, a
  `CREATE TABLE ... AS SELECT` of it, `PRAGMA integrity_check`. The collation is Python code, so the `sqlite3` shell
  and other languages' bindings cannot register it: inspect such columns from Python, on a connection that has called
  `register_decimal_collation(conn)` (below).

## Migrating a file

`SqliteStoreFormatError` asks for the file to be migrated when a stored table no longer holds the declared shape,
for instance a `NUMERIC` column made before 0.102.0, which has no collation and compares as text. Stop the
application (the script does not take the store's lock), register the collation on the script's connection before
any statement, and rebuild the table under the new declaration with its rows copied over. For a table whose
`NUMERIC` columns lack the collation:

```python
import sqlite3

from threetears.core.backends.sqlite_file import register_decimal_collation

conn = sqlite3.connect("/var/lib/app/state.sqlite", isolation_level=None)
register_decimal_collation(conn)        # first: the copy compares and indexes the NUMERIC columns
(made,) = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'priced'").fetchone()
conn.execute("BEGIN")
conn.execute('ALTER TABLE "priced" RENAME TO "priced_old"')
conn.execute(made.replace("tt3_decimal TEXT", "tt3_decimal TEXT COLLATE tt3_decimal"))
conn.execute('INSERT INTO "priced" SELECT * FROM "priced_old"')
conn.execute('DROP TABLE "priced_old"')    # its indexes go with it; the store makes the unique ones again
conn.execute("COMMIT")
conn.close()
```

The copy is refused (`UNIQUE constraint failed`) where the old table held one number under two texts (`1.5` and
`1.50`) in a key or unique index: the collation makes them one value, as Postgres does, so decide which row to keep
first. The next `register_schema` takes the rebuilt table and creates its unique indexes.

## The L1 in front

The L1 is the ordinary SQLite cache, its eviction budget and LRU included: an evicted row is read back from the
file, so no eviction loses one.

## Limits

- The statements are those the Postgres store generates, with `$N` placeholders and `::type` casts rewritten.
  Statements written for Postgres alone (`= ANY($1::uuid[])`, `jsonb` operators, `COPY`, Postgres functions) fail as
  SQLite reports them, so the collection features built on them -- change notes, scope epochs, delta files, Arrow
  copies, partition loads, `bypassing_write` over raw SQL -- are Postgres features.
- A `NUMERIC` is kept as its decimal text under an exact decimal collation, so every filter, order, `min`/`max`, key
  and unique index compares it by value, as Postgres does: `1.50` and `1.5` are one value (it reads back as written,
  where Postgres pads to the column's scale). A store file whose table has a `NUMERIC` column made before 0.102.0 has
  no such collation, and SQLite cannot add one in place: the store refuses the table (`SqliteStoreFormatError`, naming
  the column), and the table is made anew under the declared schema with its rows copied over ("Migrating a file",
  above), or the file moved aside. Any client that compares such a column needs the collation registered ("The
  decimal collation", under "The file").
- A list of strings (`STRING_LIST_TYPE`) is kept as the JSON text of the list, under its own declared type. It
  is a value column only: no filter, key or index reads into it. A row with no list reads back `[]`, as on every
  store.
- A calendar date (`DATE_TYPE`) is kept as its ISO text, which sorts and compares as the date. It is written from a
  `date` or its ISO text and never from an instant. A float (`FLOAT_TYPE`) is kept as `REAL`. On every store a float
  is a value column only: a `RowFilter` refuses it, because a float compares inexactly and differently on each
  engine. Keep money and counts in a `NUMERIC` or an integer.
- One machine. On many machines use Postgres (and L2); a deployment moves by configuration.
