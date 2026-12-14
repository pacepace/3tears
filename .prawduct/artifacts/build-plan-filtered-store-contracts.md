---
artifact: build-plan
version: 1
scope: filtered-store-contracts
branch: feat/filtered-store-contracts
depends_on: [build-plan-bigquery-l3.md]
partition: "serial -- one filter value every new contract reads, three stores that each spell it"
governed_by: [owner-rulings.md 2026-12-13, owner-rulings.md 2026-12-13 (later), owner-rulings.md 2026-11-29 (temporary)]
last_validated: 2026-12-13
---

# Build plan: filtered reads, filtered deletes and nearest-vector reads as store contracts

Off `feat/bigquery-l3` (this branch carries that one until it lands). One PR, area core, into develop. Critic mode:
one boundary review at the end (owner ruling 2026-11-29, temporary).

The consumer this is built for is an application outside this repo; this repo is public, so no consumer is named in
it. The owner holds the reference to it.

## Goals

Response taken: build. Owner ruling 2026-12-13: an application's store may have no method outside the contracts
here; each operation an outside store has and no contract names is added as an optional contract every SQL store
that can answer it implements, or is dropped. Owner ruling 2026-12-13 (later), "B": the shared contracts only; the
keyed helpers stay on Postgres (issue 1506).

Product: three optional protocols in `packages/core/src/threetears/core/backends/protocol.py`, none taking SQL, and
the value they are asked with:

- `FilteredReadingStore.fetch_where`: the rows a `RowFilter` names, chosen columns, in key order, or the newest few
  by a column.
- `FilterDeletingStore.delete_where`: delete the rows one or several `RowFilter`s name; an empty filter is refused.
- `NearestReadingStore.fetch_nearest`: the rows nearest a vector, within a `RowFilter`.

Success:

- One shared contract, `packages/core/tests/filtered_contract.py`, passes on the Postgres store (integration), the
  SQLite store (unit) and the BigQuery store (live), the same cases with the same answers. The nearest-vector cases
  run on Postgres and BigQuery; the SQLite store does not claim that protocol.
- `packages/core/tests/l3_contract.py` has no diff.
- No store gains a public method outside a protocol.

Level: large (a public surface three stores implement).

Not in this plan: the keyed helpers on SQLite or BigQuery (issue 1506); a collection-level method over these
contracts (`SchemaBackedCollection` reads through them when a consumer asks for one); counts (the outside store's
count existed for an append-only table, which no store here keeps).

## Decisions taken (inferred unless marked; flag at the boundary)

- DECISION: the filter is a frozen value, `RowFilter`, in
  `packages/core/src/threetears/core/backends/row_filter.py`, with one field a kind of condition, all joined by AND:
  - `equals`: column -> value; `None` matches a null (as `DurableStore.scan` reads it).
  - `among`: column -> values; the column holds one of them. An empty set names no row.
  - `not_among`: column -> values; the column holds none of them. A null column never matches (SQL's `NOT IN`), so no
    values names every row whose column holds a value: still a condition, on every store.
  - `not_null`: columns that hold a value.
  - `like_any`: column -> patterns; the column matches one. `%` is any run, `_` any one character, matched by case;
    a pattern holding a backslash is refused, because the engines escape differently.
  - `older_than`: column -> instant; the column is null or before it.
  - `within`: `Membership(column, table, select_column, equals)` values; the column holds a value the other
    registered table's `select_column` holds among its rows matching `equals`.
- DECISION: every column and table a filter names is checked against the registered schema before any statement is
  built; an unknown one is a `ValueError` naming it. No name reaches a statement unquoted.
- DECISION: `fetch_where` pages as `scan` pages: by the declared index `equals` leads
  (`TableSchema.keyset_order`), under the transport's row cap. An empty filter reads every row, as `scan({})` does.
  With `newest_by` it is one statement, `ORDER BY <column> DESC, <key>` with `limit` required and at most the row
  cap. `limit` without `newest_by` stops the paging at that many rows in key order.
- DECISION: `delete_where` refuses an empty filter (`ValueError`): a whole-table delete is `truncate`. On Postgres
  and SQLite it deletes as `fetch_where` reads: a page of the named rows' keys read, those rows deleted by key, until
  a filter names none, all in one transaction (the caller's when given). One `DELETE ... WHERE <filter>` a filter was
  built first and the no-whole-reads gate named it a whole read, rightly: nothing keys it. BigQuery holds no index
  and a job reads the columns its filter names however the rows are named, so there it is one statement for as many
  filters as a job's parameters hold (a statement is a job of about a second). Returns rows deleted. Refused on a
  versioned or stamped table, as `delete` is.
- DECISION: `fetch_nearest` offers cosine and euclidean distance. It answers `(row, distance)` pairs nearest first,
  rows at one distance in no promised order. A row with no vector (null; on BigQuery the empty array a null is
  stored as) is never answered, nor under cosine a row of zeros. The read is pinned (the owner, 2026-12-13): the
  filter names at least one column by a value in `equals`, and the table's schema declares a vector index of the
  column; both are refused by every store before any statement. Postgres reads through the keyed helper this repo
  already has (`read_nearest`: the distance alone under the limit, so a declared hnsw or ivfflat index answers it),
  no second statement written. BigQuery calls `VECTOR_SEARCH`, which uses a vector index when the table was given
  one and compares every named row when it has none; the store has no "is the index ready" question for a caller
  to ask. pgvector holds a vector in single precision, so the stores' distances agree to about seven digits.
- DECISION (the owner, 2026-12-13): the no-whole-reads gate passes the Postgres store's `fetch_nearest` as one
  reviewed shape (`_store_nearest`): `read_nearest` in that method, ordered by a `Nearest` written at the call,
  after the method has called `nearest_checked`. The same call anywhere else, or before the check, is still named.
- DECISION: one renderer walks a `RowFilter` and asks the store's spelling for each piece (quote a name, bind a
  value against its column, a membership test, a pattern test). Postgres binds a set as one array parameter; SQLite
  as a parameter a value; BigQuery as one typed array parameter. SQLite's `LIKE` ignores case, so its spelling is
  `GLOB` with the pattern translated.
- DECISION: dropped with no contract, because no caller remains once a table holds one row a key: latest row a key,
  distinct count, row count, the write-mode switch, delete by a range. Bulk load is `BulkDurableStore.upsert_many`.

## Chunk 01: the filter and the filtered read

- `packages/core/src/threetears/core/backends/row_filter.py`: `RowFilter`, `Membership`, validation against a
  schema, the renderer and the spelling it asks.
- `packages/core/src/threetears/core/backends/protocol.py`: `FilteredReadingStore`.
- `fetch_where` on `packages/core/src/threetears/core/backends/sql.py`,
  `packages/core/src/threetears/core/backends/sqlite_file.py` and
  `packages/core/src/threetears/core/backends/bigquery/store.py` (its statement in
  `packages/core/src/threetears/core/backends/bigquery/writes.py`).
- Tests: `packages/core/tests/unit/backends/test_row_filter.py`; `packages/core/tests/filtered_contract.py` run by
  `packages/core/tests/unit/backends/test_sqlite_filtered_contract.py`,
  `packages/core/tests/integration/test_sql_filtered_contract.py` and
  `packages/core/tests/live/test_bigquery_filtered_contract_live.py`.

Done when: the unit files pass on the pool; the integration file passes (`scripts/test-integration.sh`); the live
file passes locally; lint and `typecheck.sh core` pass.

## Chunk 02: the filtered delete

- `FilterDeletingStore` in the protocol file; `delete_where` on the three stores; its cases added to
  `packages/core/tests/filtered_contract.py`.

Done when: as chunk 01.

## Chunk 03: the nearest-vector read

**Foreign API:** BigQuery `VECTOR_SEARCH`; pgvector distance operators.

Step 0 (probe, live, before any code): `VECTOR_SEARCH` over a filtered subquery with no vector index, with a
parameter as the query vector; what it answers for a row holding the empty array; the distance it reports for
cosine and euclidean against pgvector's for the same vectors.

- `NearestReadingStore` and `Distance` in the protocol file; `fetch_nearest` on the Postgres and BigQuery stores;
  its cases in `packages/core/tests/filtered_contract.py` as a separate contract class the SQLite file does not
  subclass.

Done when: as chunk 01, the probe's answers recorded here.

The probe's answers (2026-12-13, a seven-row table of three-wide vectors, no vector index):

- `VECTOR_SEARCH` takes a filtered subquery as its base, a parameter as the query vector and a parameter as `top_k`,
  and runs inside a session's transaction, where it reads a row the transaction wrote.
- One row holding the empty array, or a query vector of another width, fails the whole statement ("Array inputs are
  not equal in length"). The store leaves out the rows holding no vector and checks the query's width itself.
- Under cosine one row holding only zeros fails the whole statement ("Cannot compute cosine distance against zero
  vector"). pgvector answers NaN for the same row. A row with no direction is left out under cosine by both stores,
  and a query vector of only zeros is refused.
- The distances are the mathematical ones, pgvector's: cosine `1 - similarity`, euclidean the L2 length.
  `COSINE_DISTANCE` and `EUCLIDEAN_DISTANCE` with `ORDER BY ... LIMIT` answer the same rows and distances.
- Rows at one distance come in no promised order from `VECTOR_SEARCH`.
- A filter that names no row answers no row.

## Chunk 04: the record

- `docs/adoption/core.md`, `docs/adoption/core-sqlite.md`, `docs/adoption/core-bigquery.md`: what each store
  answers; `CHANGELOG.md`; `.prawduct/changes/filtered-store-contracts.md`;
  `tests/enforcement/_public_api_consumers.txt`.

Done when: the enforcement suite, the core suite and the whole-repo suite pass on the pool apart from the tests
that fail on develop itself; the boundary review is clean.
